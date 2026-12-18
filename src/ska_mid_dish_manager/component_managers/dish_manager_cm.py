"""Component manager for a DishManager tango device."""

import base64
import json
import logging
import os
import threading
import time
from enum import IntEnum
from functools import partial
from threading import Lock
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

import requests
import tango
from ska_control_model import (
    AdminMode,  # ty: ignore[deprecated]
    CommunicationStatus,
    HealthState,
    ResultCode,
    TaskStatus,
)
from ska_control_model.future import ControlMode
from ska_mid_dish_dcp_lib.device.b5dc_device_mappings import (
    B5dcPllState,
)
from ska_tango_base import faults
from ska_tango_base.executor import TaskAborted, TaskExecutor
from ska_tango_base.software_bus import AttrSignal, SharingObserver, Signal
from ska_tango_base.type_hints import ProgressCallbackType

from ska_mid_dish_manager.component_managers.ap_manager_cm import APComponentManager
from ska_mid_dish_manager.component_managers.b5dc_cm import B5DCComponentManager
from ska_mid_dish_manager.component_managers.base_component_manager import BaseComponentManager
from ska_mid_dish_manager.component_managers.component_manager_types import SubComponentManagers
from ska_mid_dish_manager.component_managers.ds_cm import DSComponentManager
from ska_mid_dish_manager.component_managers.spf_cm import SPFComponentManager
from ska_mid_dish_manager.component_managers.spfrx_cm import SPFRxComponentManager
from ska_mid_dish_manager.component_managers.wms_cm import WMSComponentManager
from ska_mid_dish_manager.models.abort_sequence_command_handler import AbortSequenceCommandHandler
from ska_mid_dish_manager.models.command_actions import (
    ConfigureBand6Action,
    ConfigureBandActionSequence,
    InterlockAckAction,
    SetMaintenanceModeAction,
    SetOperateModeAction,
    SetStandbyFPModeAction,
    SetStandbyLPModeAction,
    SlewAction,
    TrackAction,
    TrackLoadStaticOffAction,
    TrackStopAction,
)
from ska_mid_dish_manager.models.constants import (
    BAND_POINTING_MODEL_PARAMS_LENGTH,
    DEFAULT_ACTION_TIMEOUT_S,
    DSC_MIN_POWER_LIMIT_KW,
    MAINTENANCE_MODE_ACTIVE_PROPERTY,
    MAINTENANCE_MODE_FALSE_VALUE,
    MAINTENANCE_MODE_TRUE_VALUE,
    MEAN_WIND_SPEED_THRESHOLD_MPS,
    OPERATOR_TAG,
    TZ_DATA_DOWNLOAD_TIMEOUT_S,
    TZ_DATA_URL_ENV_VAR,
    WIND_GUST_THRESHOLD_MPS,
)
from ska_mid_dish_manager.models.dish_enums import (
    Band,
    CapabilityStates,
    DishDevice,
    DishMode,
    DscCmdAuthType,
    DscCtrlState,
    DSOperatingMode,
    DSPowerState,
    IndexerPosition,
    NoiseDiodeMode,
    PointingState,
    PowerState,
    SPFBandInFocus,
    SPFCapabilityStates,
    SPFHealthState,
    SPFOperatingMode,
    SPFPowerState,
    SPFRxCapabilityStates,
    SPFRxOperatingMode,
    TrackInterpolationMode,
    TrackTableLoadMode,
)
from ska_mid_dish_manager.models.dish_state_transition import StateTransition
from ska_mid_dish_manager.utils.decorators import (
    last_command_failure_decorator,
)
from ska_mid_dish_manager.utils.input_validation import (
    ConfigureBandValidationError,
    validate_configure_band_input,
)
from ska_mid_dish_manager.utils.schedulers import WatchdogTimer
from ska_mid_dish_manager.utils.ska_epoch_to_tai import get_current_tai_timestamp_from_unix_time
from ska_mid_dish_manager.utils.tango_helpers import TangoDbAccessor


class DishManagerComponentManager(SharingObserver, BaseComponentManager):
    """A component manager for DishManager.

    It watches the component managers of the subservient devices
    (DS, SPF, SPFRX, WMS) to aggregate the state of Dish LMC.

    The connection states of the subservient devices are published on the device's
    signal bus, through the ``*_connection_state`` signals below, rather than through
    component state. DishManager creates this component manager when the bus is
    shared (``ComponentManagerMixin.on_new_shared_bus``), so the signals are named
    ``._component_manager.<signal>``.
    """

    # Connection states published on the signal bus. Each starts as DISABLED when the
    # bus is shared with this component manager.
    spf_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    spfrx_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    ds_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    wms_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    b5dc_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    # connection of the DS manager to the dish structure controller
    dsc_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    # connection of the B5DC proxy to the B5DC server
    b5dc_server_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )

    def __init__(
        self,
        logger: logging.Logger,
        build_state_callback,
        quality_state_callback,
        tango_device_name: str,
        ds_device_fqdn: str,
        ap_manager_device_fqdn: str,
        spf_device_fqdn: str,
        spfrx_device_fqdn: str,
        b5dc_device_fqdn: str,
        action_timeout_s: float,
        *args,
        wms_device_names: List[str] = [],
        wind_stow_callback: Optional[Callable] = None,
        check_component_controlled: Optional[Callable] = None,
        clear_scan_id_callback: Optional[Callable] = None,
        record_command_callback: Optional[Callable[[str, bool], None]] = None,
        last_command_failure_callback: Optional[Callable[[tuple[str, str, str]], None]] = None,
        last_tango_event_error_callback: Optional[Callable[[str, str, str, str], None]] = None,
        abort_lrc_callback: Optional[Callable] = None,
        health_report_callback: Optional[Callable[[HealthState, List[str]], None]] = None,
        **kwargs,
    ):
        self.logger = logger
        self.tango_device_name = tango_device_name
        self._tango_db_accessor = TangoDbAccessor(logger, tango_device_name)
        default_watchdog_timeout = kwargs.pop("default_watchdog_timeout", 0.0)
        default_mean_wind_speed_threshold = kwargs.pop(
            "default_mean_wind_speed_threshold", MEAN_WIND_SPEED_THRESHOLD_MPS
        )
        default_wind_gust_threshold = kwargs.pop(
            "default_wind_gust_threshold", WIND_GUST_THRESHOLD_MPS
        )

        # Select the correct dish dtructure type or fail if both configured
        if ds_device_fqdn and ap_manager_device_fqdn:
            raise tango.DevFailed(
                "Failed to instantiate dish manager while both the "
                f"DS Manager FQDN [{ds_device_fqdn}] and the AP Manager "
                f"FQDN [{ap_manager_device_fqdn}] are configured. Please configure only one of "
                "the dish structure FQDN properties, disabling the other by setting it to an "
                "empty string."
            )
        elif ap_manager_device_fqdn:
            self.logger.debug(
                f"The AP Manager at [{ap_manager_device_fqdn}] is being configured "
                "as the monitored and controller dish structure instance."
            )
            ds_device_fqdn = ap_manager_device_fqdn

        default_dish_mode = DishMode.UNKNOWN
        # Check tangodb whether maintenance mode is active
        if self._is_maintenance_mode_active():
            self.logger.info(
                "Initialising dish manager dishMode with %s.",
                DishMode.MAINTENANCE,
                extra=OPERATOR_TAG,
            )
            default_dish_mode = DishMode.MAINTENANCE

        # clean up WMSDeviceNames
        configured_wms_devices: list[str] = list(wms_device_names) or []
        # filter out empty strings from the list
        configured_wms_devices: list[str] = [
            instance for instance in configured_wms_devices if instance
        ]

        super().__init__(
            logger,
            *args,
            dishmode=default_dish_mode,
            configuredband=Band.NONE,
            capturing=False,
            pointingstate=PointingState.UNKNOWN,
            b1capabilitystate=CapabilityStates.UNKNOWN,
            b2capabilitystate=CapabilityStates.UNKNOWN,
            b3capabilitystate=CapabilityStates.UNKNOWN,
            b4capabilitystate=CapabilityStates.UNKNOWN,
            b5acapabilitystate=CapabilityStates.UNKNOWN,
            b5bcapabilitystate=CapabilityStates.UNKNOWN,
            band0pointingmodelparams=[],
            band1pointingmodelparams=[],
            band2pointingmodelparams=[],
            band3pointingmodelparams=[],
            band4pointingmodelparams=[],
            band5apointingmodelparams=[],
            band5bpointingmodelparams=[],
            spfcontrolmode=ControlMode.MONITOR_AND_CONTROL,
            spfrxcontrolmode=ControlMode.MONITOR_AND_CONTROL,
            b5dccontrolmode=ControlMode.MONITOR_AND_CONTROL,
            noisediodemode=NoiseDiodeMode.OFF,
            periodicnoisediodepars=[0, 0, 0],
            pseudorandomnoisediodepars=[0, 0, 0],
            isklocked=False,
            spectralinversion=False,
            actstaticoffsetvaluexel=0.0,
            actstaticoffsetvalueel=0.0,
            tracktablecurrentindex=None,
            tracktableendindex=None,
            achievedtargetlock=False,
            dsccmdauth=DscCmdAuthType.NO_AUTHORITY,
            desiredpointingaz=[0.0, 0.0],
            desiredpointingel=[0.0, 0.0],
            achievedpointing=[0.0, 0.0, 0.0],
            dscpowerlimitkw=DSC_MIN_POWER_LIMIT_KW,
            powerstate=PowerState.LOW,
            attenuation1polhx=0.0,
            attenuation1polvy=0.0,
            attenuation2polhx=0.0,
            attenuation2polvy=0.0,
            attenuationpolhx=0.0,
            attenuationpolvy=0.0,
            kvalue=0,
            scanid="",
            trackinterpolationmode=TrackInterpolationMode.SPLINE,
            lastwatchdogreset=0.0,
            watchdogtimeout=default_watchdog_timeout,
            autowindstowenabled=False,
            meanwindspeed=-1,
            windgust=-1,
            dscctrlstate=DscCtrlState.NO_AUTHORITY,
            rfcmplllock=B5dcPllState.NOT_LOCKED,
            rfcmhattenuation=0.0,
            rfcmvattenuation=0.0,
            rftemperature=0.0,
            rfcmpsupcbtemperature=0.0,
            hpolrfpowerin=0.0,
            hpolrfpowerout=0.0,
            vpolrfpowerin=0.0,
            vpolrfpowerout=0.0,
            rfcmfrequency=0.0,
            clkphotodiodecurrent=0.0,
            actiontimeoutseconds=action_timeout_s,
            b1lnahpowerstate=False,
            b2lnahpowerstate=False,
            b1lnavpowerstate=False,
            b2lnavpowerstate=False,
            b3lnapowerstate=False,
            b4lnapowerstate=False,
            b5alnapowerstate=False,
            b5blnapowerstate=False,
            dscerrorstatus="OK",
            dscwarningstatus="OK",
            dscsafetystatus="OK",
            b1healthstate=SPFHealthState.UNKNOWN,
            b2healthstate=SPFHealthState.UNKNOWN,
            b345healthstate=SPFHealthState.UNKNOWN,
            **kwargs,
        )
        self._build_state_callback = build_state_callback
        self._quality_state_callback = quality_state_callback
        self._wind_stow_callback = wind_stow_callback
        self._check_component_controlled = check_component_controlled
        self.clear_scan_id_callback = clear_scan_id_callback
        self._record_command_callback = record_command_callback
        self._last_command_failure_callback = last_command_failure_callback
        self._last_tango_event_error_callback = last_tango_event_error_callback
        self._abort_lrc_callback = abort_lrc_callback
        self._health_report_callback = health_report_callback
        self._state_transition = StateTransition()
        self._state_update_lock = Lock()
        self._stop_event = threading.Event()
        self.watchdog_timer = WatchdogTimer(
            callback_on_timeout=self._stow_on_watchdog_expiry,
        )
        self._abort_sequence_in_progress = False
        self._wind_stow_active = False
        self._reset_alarm = False
        self._wind_limits = {
            "WindGustThreshold": default_wind_gust_threshold,
            "MeanWindSpeedThreshold": default_mean_wind_speed_threshold,
        }

        # SPF has to go first
        self.sub_component_managers: dict[str, SubComponentManagers] = {
            "SPF": SPFComponentManager(
                spf_device_fqdn,
                logger,
                self._state_update_lock,
                operatingmode=SPFOperatingMode.UNKNOWN,
                powerstate=SPFPowerState.UNKNOWN,
                healthstate=SPFHealthState.UNKNOWN,
                bandinfocus=SPFBandInFocus.UNKNOWN,
                b1capabilitystate=SPFCapabilityStates.UNAVAILABLE,
                b2capabilitystate=SPFCapabilityStates.UNAVAILABLE,
                b3capabilitystate=SPFCapabilityStates.UNAVAILABLE,
                b4capabilitystate=SPFCapabilityStates.UNAVAILABLE,
                b5acapabilitystate=SPFCapabilityStates.UNAVAILABLE,
                b5bcapabilitystate=SPFCapabilityStates.UNAVAILABLE,
                b1lnahpowerstate=False,
                b2lnahpowerstate=False,
                b1lnavpowerstate=False,
                b2lnavpowerstate=False,
                b3lnapowerstate=False,
                b4lnapowerstate=False,
                b5alnapowerstate=False,
                b5blnapowerstate=False,
                b1healthstate=SPFHealthState.UNKNOWN,
                b2healthstate=SPFHealthState.UNKNOWN,
                b345healthstate=SPFHealthState.UNKNOWN,
                communication_state_callback=partial(
                    self._sub_device_communication_state_changed, DishDevice.SPF
                ),
                component_state_callback=partial(
                    self._sub_device_component_state_changed, DishDevice.SPF
                ),
                quality_state_callback=self._quality_state_callback,
                tango_error_callback=self._sub_device_tango_error_occurred,
                check_component_controlled=self._check_component_controlled,
            ),
            # Override DS subcomponent manager to use APComponentManager if
            # the APFqdn property is configured
            "DS": APComponentManager(
                ds_device_fqdn,
                logger,
                self._state_update_lock,
                healthstate=HealthState.UNKNOWN,
                operatingmode=DSOperatingMode.UNKNOWN,
                pointingstate=PointingState.UNKNOWN,
                achievedtargetlock=None,
                dsccmdauth=DscCmdAuthType.NO_AUTHORITY,
                configuretargetlock=None,
                indexerposition=IndexerPosition.UNKNOWN,
                powerstate=DSPowerState.UNKNOWN,
                desiredpointingaz=[0.0, 0.0],
                desiredpointingel=[0.0, 0.0],
                achievedpointing=[0.0, 0.0, 0.0],
                feedindexermoving=False,
                band0pointingmodelparams=[],
                band1pointingmodelparams=[],
                band2pointingmodelparams=[],
                band3pointingmodelparams=[],
                band4pointingmodelparams=[],
                band5apointingmodelparams=[],
                band5bpointingmodelparams=[],
                dscpowerlimitkw=DSC_MIN_POWER_LIMIT_KW,
                trackinterpolationmode=None,
                actstaticoffsetvaluexel=None,
                actstaticoffsetvalueel=None,
                tracktablecurrentindex=0,
                tracktableendindex=0,
                dscctrlstate=DscCtrlState.NO_AUTHORITY,
                connectionstate=CommunicationStatus.DISABLED,
                dscerrorstatus="OK",
                dscwarningstatus="OK",
                dscsafetystatus="OK",
                communication_state_callback=partial(
                    self._sub_device_communication_state_changed, DishDevice.DS
                ),
                component_state_callback=partial(
                    self._sub_device_component_state_changed, DishDevice.DS
                ),
                quality_state_callback=self._quality_state_callback,
                tango_error_callback=self._sub_device_tango_error_occurred,
                check_component_controlled=self._check_component_controlled,
            )
            if ap_manager_device_fqdn
            else DSComponentManager(
                ds_device_fqdn,
                logger,
                self._state_update_lock,
                healthstate=HealthState.UNKNOWN,
                operatingmode=DSOperatingMode.UNKNOWN,
                pointingstate=PointingState.UNKNOWN,
                achievedtargetlock=None,
                dsccmdauth=DscCmdAuthType.NO_AUTHORITY,
                configuretargetlock=None,
                indexerposition=IndexerPosition.UNKNOWN,
                feedindexermoving=False,
                powerstate=DSPowerState.UNKNOWN,
                desiredpointingaz=[0.0, 0.0],
                desiredpointingel=[0.0, 0.0],
                achievedpointing=[0.0, 0.0, 0.0],
                band0pointingmodelparams=[],
                band1pointingmodelparams=[],
                band2pointingmodelparams=[],
                band3pointingmodelparams=[],
                band4pointingmodelparams=[],
                band5apointingmodelparams=[],
                band5bpointingmodelparams=[],
                dscpowerlimitkw=DSC_MIN_POWER_LIMIT_KW,
                trackinterpolationmode=TrackInterpolationMode.SPLINE,
                actstaticoffsetvaluexel=None,
                actstaticoffsetvalueel=None,
                tracktablecurrentindex=0,
                tracktableendindex=0,
                dscctrlstate=DscCtrlState.NO_AUTHORITY,
                connectionstate=CommunicationStatus.DISABLED,
                dscerrorstatus="OK",
                dscwarningstatus="OK",
                dscsafetystatus="OK",
                communication_state_callback=partial(
                    self._sub_device_communication_state_changed, DishDevice.DS
                ),
                component_state_callback=partial(
                    self._sub_device_component_state_changed, DishDevice.DS
                ),
                quality_state_callback=self._quality_state_callback,
                tango_error_callback=self._sub_device_tango_error_occurred,
                check_component_controlled=self._check_component_controlled,
            ),
            "SPFRX": SPFRxComponentManager(
                spfrx_device_fqdn,
                logger,
                self._state_update_lock,
                operatingmode=SPFRxOperatingMode.UNKNOWN,
                configuredband=Band.NONE,
                datafibercheck=False,  # Maps to Dish Managers "capturing" attribute
                healthstate=HealthState.UNKNOWN,
                attenuationpolhx=0.0,
                attenuationpolvy=0.0,
                attenuation1polhx=0.0,
                attenuation1polvy=0.0,
                attenuation2polhx=0.0,
                attenuation2polvy=0.0,
                kvalue=0,
                b1capabilitystate=SPFRxCapabilityStates.UNKNOWN,
                b2capabilitystate=SPFRxCapabilityStates.UNKNOWN,
                b3capabilitystate=SPFRxCapabilityStates.UNKNOWN,
                b4capabilitystate=SPFRxCapabilityStates.UNKNOWN,
                b5acapabilitystate=SPFRxCapabilityStates.UNKNOWN,
                b5bcapabilitystate=SPFRxCapabilityStates.UNKNOWN,
                noisediodemode=NoiseDiodeMode.OFF,
                periodicnoisediodepars=[0, 0, 0],
                pseudorandomnoisediodepars=[0, 0, 0],
                adminmode=AdminMode.OFFLINE,
                communication_state_callback=partial(
                    self._sub_device_communication_state_changed, DishDevice.SPFRX
                ),
                component_state_callback=partial(
                    self._sub_device_component_state_changed, DishDevice.SPFRX
                ),
                quality_state_callback=self._quality_state_callback,
                tango_error_callback=self._sub_device_tango_error_occurred,
                check_component_controlled=self._check_component_controlled,
            ),
        }

        # Enable WMS
        if configured_wms_devices:
            self.sub_component_managers["WMS"] = WMSComponentManager(
                wms_device_names=configured_wms_devices,
                logger=logger,
                component_state_callback=self._evaluate_wind_speed_averages,
                communication_state_callback=partial(
                    self._update_connection_state_attribute, DishDevice.WMS
                ),
                state_update_lock=self._state_update_lock,
                meanwindspeed=-1,
                windgust=-1,
            )

        # Enable B5DC
        if b5dc_device_fqdn:
            self.sub_component_managers["B5DC"] = B5DCComponentManager(
                b5dc_device_fqdn,
                logger=logger,
                state_update_lock=self._state_update_lock,
                rfcmHAttenuation=0.0,
                rfcmVAttenuation=0.0,
                rfcmPllLock=B5dcPllState.NOT_LOCKED,
                rfTemperature=0.0,
                rfcmPsuPcbTemperature=0.0,
                hPolRfPowerIn=0.0,
                hPolRfPowerOut=0.0,
                vPolRfPowerIn=0.0,
                vPolRfPowerOut=0.0,
                rfcmFrequency=0.0,
                clkPhotodiodeCurrent=0.0,
                connectionstate=CommunicationStatus.DISABLED,
                communication_state_callback=partial(
                    self._sub_device_communication_state_changed, DishDevice.B5DC
                ),
                component_state_callback=partial(
                    self._sub_device_component_state_changed, DishDevice.B5DC
                ),
                tango_error_callback=self._sub_device_tango_error_occurred,
                check_component_controlled=self._check_component_controlled,
            )

        self.direct_mapped_attrs = {
            "DS": [
                "achievedPointing",
                "desiredPointingAz",
                "desiredPointingEl",
                "achievedTargetLock",
                "dscCmdAuth",
                "trackInterpolationMode",
                "actStaticOffsetValueXel",
                "actStaticOffsetValueEl",
                "trackTableCurrentIndex",
                "trackTableEndIndex",
                "dscCtrlState",
                "dscerrorstatus",
                "dscwarningstatus",
                "dscsafetystatus",
            ],
            "SPFRX": [
                "noiseDiodeMode",
                "periodicNoiseDiodePars",
                "pseudoRandomNoiseDiodePars",
                "isKLocked",
                "spectralInversion",
                "attenuation1PolHX",
                "attenuation1PolVY",
                "attenuation2PolHX",
                "attenuation2PolVY",
                "attenuationPolHX",
                "attenuationPolVY",
            ],
            "SPF": [
                "b1LnaHPowerState",
                "b2LnaHPowerState",
                "b1LnaVPowerState",
                "b2LnaVPowerState",
                "b3LnaPowerState",
                "b4LnaPowerState",
                "b5aLnaPowerState",
                "b5bLnaPowerState",
                "b1HealthState",
                "b2HealthState",
                "b345HealthState",
            ],
            "B5DC": [
                "rfcmPllLock",
                "rfcmHAttenuation",
                "rfcmVAttenuation",
                "clkPhotodiodeCurrent",
                "rfcmFrequency",
                "rfTemperature",
                "rfcmPsuPcbTemperature",
                "hPolRfPowerIn",
                "hPolRfPowerOut",
                "vPolRfPowerIn",
                "vPolRfPowerOut",
            ],
        }

        self.abort_sequence_handler = AbortSequenceCommandHandler(self)
        # Trigger initial Astropy import to avoid first-call latency later
        get_current_tai_timestamp_from_unix_time()

    @property
    def wind_stow_active(self) -> bool:
        """Indicates whether the dish has been automatically stowed due to strong winds."""
        return self._wind_stow_active

    @wind_stow_active.setter
    def wind_stow_active(self, value):
        """Sets the wind stow active state.

        When True, it means the dish is stowed due to strong wind and prevents repeated stow
        commands while wind remains high. The device sets it back to False after the wind
        alarm is cleared.
        """
        self._wind_stow_active = value

    @property
    def reset_alarm(self) -> bool:
        """Indicates whether the wind stow alarm can be cleared."""
        return self._reset_alarm

    @reset_alarm.setter
    def reset_alarm(self, value):
        """Sets the flag to indicate whether the wind stow alarm can be cleared.

        This should be set to True only after wind speeds have dropped back to safe levels.
        """
        self._reset_alarm = value

    @property
    def abort_sequence_in_progress(self) -> bool:
        """Indicates whether an abort scan is currently in progress."""
        return self._abort_sequence_in_progress

    @abort_sequence_in_progress.setter
    def abort_sequence_in_progress(self, value: bool):
        """Sets the abort scan in progress state."""
        self._abort_sequence_in_progress = value

    # --------------
    # Helper methods
    # --------------
    def get_current_tai_offset_from_dsc_with_manual_fallback(self) -> float:
        """Try and get the TAI offset from the DSManager or APManager device.
        Or calulate it manually if that fails.
        """
        try:
            ds_cm: DSComponentManager | APComponentManager = cast(
                DSComponentManager | APComponentManager, self.sub_component_managers["DS"]
            )
            task_status, msg = ds_cm.execute_command("GetCurrentTAIOffset", None)
        except (ConnectionError, KeyError):
            self.logger.debug("Calculating TAI offset manually.")
            return get_current_tai_timestamp_from_unix_time()

        if task_status == TaskStatus.FAILED:
            self.logger.debug("Calculating TAI offset manually.")
            return get_current_tai_timestamp_from_unix_time()
        return float(msg)

    def is_device_ignored(self, device: str):
        """Check whether the given device is ignored."""
        if device == "SPF":
            return self.check_device_control_mode("SPF") == ControlMode.NO_MONITOR_NO_CONTROL
        if device == "SPFRX":
            return self.check_device_control_mode("SPFRX") == ControlMode.NO_MONITOR_NO_CONTROL
        if device == "B5DC":
            return self.check_device_control_mode("B5DC") == ControlMode.NO_MONITOR_NO_CONTROL
        return False

    def _validate_subdevice_control_mode(
        self,
        device: str,
        mode: ControlMode,
    ) -> None:
        """Validate the control mode for a subdevice."""
        if not isinstance(mode, ControlMode):
            raise ValueError(f"Invalid {device} control mode: {mode!r}")

        if mode == ControlMode.MONITOR_NO_CONTROL:
            raise NotImplementedError(
                f"{device} control mode MONITOR_NO_CONTROL is not implemented"
            )

    def check_device_control_mode(
        self,
        device: str,
    ) -> ControlMode:
        """Return the stored control mode for a subdevice."""
        control_mode_keys = {
            "SPF": "spfcontrolmode",
            "SPFRX": "spfrxcontrolmode",
            "B5DC": "b5dccontrolmode",
        }
        return self.component_state[control_mode_keys[device]]

    def get_active_sub_component_managers(self) -> Dict:
        """Return subservient device component managers enabled for monitoring and control."""
        active_component_managers = {"DS": self.sub_component_managers["DS"]}

        if not self.is_device_ignored("SPF"):
            active_component_managers["SPF"] = self.sub_component_managers["SPF"]

        if not self.is_device_ignored("SPFRX"):
            active_component_managers["SPFRX"] = self.sub_component_managers["SPFRX"]

        if "B5DC" in self.sub_component_managers and not self.is_device_ignored("B5DC"):
            active_component_managers["B5DC"] = self.sub_component_managers["B5DC"]
        return active_component_managers

    def get_sub_device_communication_states(self) -> Dict[str, CommunicationStatus]:
        """Return the communication state of each active (non-ignored) sub-device."""
        return {
            name: cm.communication_state
            for name, cm in self.get_active_sub_component_managers().items()
        }

    def _get_device_attribute_property_value(self, attribute_name) -> Optional[str]:
        """Read memorized attributes values from TangoDB.

        :param: attribute_name: Tango attribute name
        :type attribute_name: str
        :return: value for the given attribute
        :rtype: Optional[str]
        """
        self.logger.debug("Getting attribute property value for %s.", attribute_name)
        database = tango.Database()
        attr_property = database.get_device_attribute_property(
            self.tango_device_name, attribute_name
        )
        attr_property_value = attr_property.get(attribute_name, {})

        for valid_key in ("__value", attribute_name):
            values = attr_property_value.get(valid_key)

            if values:
                return values[0]

        return None

    @staticmethod
    def _parse_control_mode_value(value: str) -> ControlMode:
        """Parse a ControlMode from its enum name or numeric string."""
        if not isinstance(value, str):
            raise ValueError(f"Invalid control mode value: {value!r}")

        value = value.strip()

        try:
            return ControlMode[value]
        except KeyError:
            pass

        try:
            return ControlMode(int(value))
        except ValueError as error:
            raise ValueError(f"Invalid control mode value: {value}") from error

    def _is_maintenance_mode_active(self) -> bool:
        """Check if MaintenanceModeActive property is set to True.

        :return: True if maintenance mode is active, False otherwise
        :rtype: bool
        """
        maintenance_mode_value = self._tango_db_accessor.get_device_property_value(
            MAINTENANCE_MODE_ACTIVE_PROPERTY
        )
        if maintenance_mode_value:
            maintenance_active = MAINTENANCE_MODE_TRUE_VALUE == maintenance_mode_value[0]
            self.logger.debug(
                "%s property value: %s",
                MAINTENANCE_MODE_ACTIVE_PROPERTY,
                maintenance_mode_value[0],
            )
            return maintenance_active
        return False

    def _set_maintenance_mode_active(self) -> None:
        """Set the MaintenanceModeActive property in TangoDB."""
        self.logger.debug("Setting MaintenanceModeActive to active.")
        self._tango_db_accessor.set_device_property_value(
            MAINTENANCE_MODE_ACTIVE_PROPERTY, MAINTENANCE_MODE_TRUE_VALUE
        )

    def _set_maintenance_mode_inactive(self) -> None:
        """Set the MaintenanceModeActive property in TangoDB."""
        self.logger.debug("Setting MaintenanceModeActive to inactive.")
        self._tango_db_accessor.set_device_property_value(
            MAINTENANCE_MODE_ACTIVE_PROPERTY, MAINTENANCE_MODE_FALSE_VALUE
        )

    def try_update_memorized_attributes_from_db(self):
        """Read memorized attributes values from TangoDB and update device attributes."""
        if "TANGO_HOST" not in os.environ:
            self.logger.debug("Not updating memorized attributes. TANGO_HOST is not set.")
            return

        self.logger.debug("Updating memorized attributes. Trying to read from database.")
        try:
            # spfControlMode
            spf_control_mode_value = self._get_device_attribute_property_value("spfControlMode")
            if spf_control_mode_value is not None:
                self.logger.debug(
                    "Updating spfControlMode value with value from database %s.",
                    spf_control_mode_value,
                )
                self.set_spf_control_mode(
                    self._parse_control_mode_value(spf_control_mode_value),
                    sync=False,
                )

            # spfrxControlMode
            spfrx_control_mode_value = self._get_device_attribute_property_value(
                "spfrxControlMode"
            )
            if spfrx_control_mode_value is not None:
                self.logger.debug(
                    "Updating spfrxControlMode value with value from database %s.",
                    spfrx_control_mode_value,
                )
                self.set_spfrx_control_mode(
                    self._parse_control_mode_value(spfrx_control_mode_value),
                    sync=False,
                )

            # B5dcControlMode
            b5dc_control_mode_value = self._get_device_attribute_property_value("b5dcControlMode")

            if b5dc_control_mode_value is not None:
                self.logger.debug(
                    "Updating b5dcControlMode value with value from database %s.",
                    b5dc_control_mode_value,
                )
                self.set_b5dc_control_mode(
                    self._parse_control_mode_value(b5dc_control_mode_value),
                    sync=False,
                )
        except tango.DevFailed:
            self.logger.debug(
                "Could not update memorized attributes. Failed to connect to database."
            )

    def _execute_stow_command(self, trigger_source: str) -> None:
        """Handle automatic stow command execution.

        :param: trigger_source: The event requesting the dish to stow.
                 It can be due to either a wind condition or communication loss from client.
        """
        self.record_command(trigger_source, True)
        if self.component_state["dishmode"] == DishMode.STOW:
            # remove any queued tasks on the task executor
            self.abort_lrc()
            self.logger.info(f"{trigger_source}: Dish is already in STOW mode, no action taken.")
            return

        retry_interval = 0.1
        self.logger.info(f"{trigger_source} transitioning dish to STOW.", extra=OPERATOR_TAG)

        self.abort_lrc()
        while not self._stop_event.is_set():
            result_code, _ = self.set_stow_mode()

            if result_code != ResultCode.FAILED:
                break
            self._stop_event.wait(retry_interval)

    def get_action_timeout(self) -> float:
        """Get the timeout (in seconds) to be used for fanned out actions."""
        return self.component_state.get("actiontimeoutseconds", DEFAULT_ACTION_TIMEOUT_S)

    def set_action_timeout(self, timeout_s: float) -> None:
        """Set the timeout (in seconds) to be used for fanned out actions."""
        if timeout_s != self.component_state["actiontimeoutseconds"]:
            self.logger.debug("Setting action timeous as %ss", timeout_s)
            self._update_component_state(actiontimeoutseconds=timeout_s)

    def check_dish_mode_for_spfc_lna_power_state(self) -> None:
        """Check if dish is in a mode that allows SPF LNA power state changes.

        SPF LNA power state changes are only allowed when the dish is in
        MAINTENANCE or OPERATE modes. Raises RuntimeError if in any other mode.
        """
        current_dish_mode = self.component_state["dishmode"]
        if current_dish_mode not in [DishMode.MAINTENANCE, DishMode.OPERATE]:
            raise RuntimeError(
                "Cannot change LNA power state while dish is not in operate or maintanance mode."
            )

    def _stow_on_watchdog_expiry(self) -> None:
        """Stow the dish on watchdog expiry and restart timer if still enabled."""
        self.logger.info("Watchdog timer has expired.", extra=OPERATOR_TAG)
        self._execute_stow_command("HeartbeatStow")

    def _reenable_watchdog_timer(self) -> None:
        """Re-enable the watchdog timer if it was disabled."""
        if not self.watchdog_timer.is_enabled() and self.component_state["watchdogtimeout"] > 0:
            self.logger.debug(
                "Re-enabling watchdog timer with timeout %s seconds.",
                self.component_state["watchdogtimeout"],
            )
            self.watchdog_timer.enable(timeout=self.component_state["watchdogtimeout"])

    def _check_b5dc_active(self) -> bool:
        """Check if B5DC is active based on the current band and configuration."""
        b5dc_manager = self.sub_component_managers.get("B5DC")
        if not b5dc_manager:
            self.logger.info("Monitoring and control not set up for B5DC device.")
            return False
        return True

    def generate_healthinfo(self) -> List[str]:
        """Report the reason for healthstate failures.

        DS reports its own real reasons via its `healthInfo` attribute. SPF, SPFRx, and B5DC don't
        expose an equivalent attribute, so they fall back to an unknown placeholder.
        """
        health_info = []

        for key, com_man in self.get_active_sub_component_managers().items():
            fqdn = com_man._tango_device_fqdn
            # a lost connection makes the cached health state stale, so report the connection
            if com_man.communication_state == CommunicationStatus.NOT_ESTABLISHED:
                health_info.append(
                    f'{fqdn}: CommunicationStatus.NOT_ESTABLISHED, ["Connection lost"]'
                )
                continue

            health_state = com_man.component_state.get("healthstate")
            if not isinstance(health_state, IntEnum):
                continue

            state_label = f"{type(health_state).__name__}.{health_state.name}"

            if key == "DS" and com_man.component_state.get("healthinfo"):
                for reason in com_man.component_state["healthinfo"]:
                    health_info.append(f'{fqdn}: {state_label}, ["{reason}"]')
            elif health_state.name == "UNKNOWN":
                health_info.append(f'{fqdn}: {state_label}, ["reason unknown"]')
            elif health_state.name == "FAILED":
                health_info.append(f'{fqdn}: {state_label}, ["Unknown failure reason"]')
            elif health_state.name == "DEGRADED":
                health_info.append(f'{fqdn}: {state_label}, ["Unknown degraded reason"]')

        return health_info

    def _update_dish_health_state_and_info(self):
        """Compute dish health state and info following health or communication state update."""
        ds_component_state_dict = self.sub_component_managers["DS"].component_state
        spf_component_state_dict = self.sub_component_managers["SPF"].component_state
        spfrx_component_state_dict = self.sub_component_managers["SPFRX"].component_state

        active_sub_component_managers = self.get_active_sub_component_managers()

        # Check the b5dc subcomponent managers exist and that the device is not ignored
        is_b5dc_monitored = "B5DC" in active_sub_component_managers

        b5dc_component_state_dict = {}
        if is_b5dc_monitored:
            b5dc_component_state_dict = self.sub_component_managers["B5DC"].component_state

        # Use the subcomponent manager objects to get the communication_state
        # directly as communicationState is not part of the component state dict
        ds_comm_state = getattr(
            active_sub_component_managers.get("DS", {}),
            "communication_state",
            CommunicationStatus.DISABLED,
        )
        spfrx_comm_state = getattr(
            active_sub_component_managers.get("SPFRX", {}),
            "communication_state",
            CommunicationStatus.DISABLED,
        )
        spf_comm_state = getattr(
            active_sub_component_managers.get("SPF", {}),
            "communication_state",
            CommunicationStatus.DISABLED,
        )
        b5dc_comm_state = getattr(
            active_sub_component_managers.get("B5DC", {}),
            "communication_state",
            CommunicationStatus.DISABLED,
        )

        new_health_state = self._state_transition.compute_dish_health_state(
            ds_comm_state,
            spfrx_comm_state,
            spf_comm_state,
            b5dc_comm_state,
            ds_component_state_dict,
            spfrx_component_state_dict if not self.is_device_ignored("SPFRX") else None,
            spf_component_state_dict if not self.is_device_ignored("SPF") else None,
            b5dc_component_state_dict if is_b5dc_monitored else None,
        )

        self.logger.info(
            (
                "Updating dish manager healthState with: [%s]. "
                "Sub-components healthStates: DS [%s], SPFRX [%s], SPF [%s]. "
                "Sub-components communication states: DS [%s], DSC [%s], SPFRX [%s], SPF [%s], "
                "B5DC Proxy [%s], B5DC Server [%s]. "
            ),
            getattr(new_health_state, "name", new_health_state),
            getattr(
                ds_component_state_dict["healthstate"],
                "name",
                ds_component_state_dict["healthstate"],
            ),
            getattr(
                spfrx_component_state_dict["healthstate"],
                "name",
                spfrx_component_state_dict["healthstate"],
            ),
            getattr(
                spf_component_state_dict["healthstate"],
                "name",
                spf_component_state_dict["healthstate"],
            ),
            getattr(ds_comm_state, "name", ds_comm_state),
            CommunicationStatus(ds_component_state_dict["connectionstate"]),
            getattr(spfrx_comm_state, "name", spfrx_comm_state),
            getattr(spf_comm_state, "name", spf_comm_state),
            getattr(b5dc_comm_state, "name", b5dc_comm_state),
            b5dc_component_state_dict.get("connectionstate", CommunicationStatus.DISABLED),
        )

        new_health_info = self.generate_healthinfo()
        self.report_health(new_health_state, new_health_info)

    def report_health(self, health_state: HealthState, health_info: list[str]) -> None:
        """Report the current health state of the dish manager.

         Adapts the computed health to what the base class report_health() accepts: it
        rejects UNKNOWN, requires an empty info list for OK and a non-empty one otherwise.
        OK with sub-device reasons (e.g. DS reporting a DSC safety status while its own
        healthState is OK) is reported as DEGRADED, so those reasons stay visible.
        :param health_state: the health state computed from the sub-devices
        :param health_info: the reasons reported by the sub-devices
        """
        if self._health_report_callback is None:
            return
        if health_state == HealthState.UNKNOWN:
            health_state = HealthState.FAILED
        if health_state == HealthState.OK:
            if not health_info:
                self._health_report_callback(HealthState.OK, [])
                return
            health_state = HealthState.DEGRADED
        self._health_report_callback(health_state, health_info or ["reason unknown"])

    def record_command(self, command: str, record_mode: bool = False) -> None:
        """Record a command issued to the dish manager."""
        if self._record_command_callback is not None:
            self._record_command_callback(command, record_mode)

    def record_last_command_failure(self, failure: Tuple[str, str, str]) -> None:
        """Forward command failures to the owning Tango device signal."""
        if self._last_command_failure_callback is not None:
            self._last_command_failure_callback(failure)

    def record_last_tango_event_error(self, error: Tuple[str, str, str, str]) -> None:
        """Forward last Tango event errors to the owning Tango device signal."""
        if self._last_tango_event_error_callback is not None:
            self._last_tango_event_error_callback(*error)

    def abort_lrc(self) -> None:
        """Abort LRCs."""
        if self._abort_lrc_callback is not None:
            self._abort_lrc_callback()

    # ---------
    # Callbacks
    # ---------

    def _refresh_communication_state(self) -> None:
        """Recompute dish manager's communication state from the active sub-devices.

        All ESTABLISHED gives ESTABLISHED, any NOT_ESTABLISHED gives NOT_ESTABLISHED,
        otherwise DISABLED.

        Pushes on every call, not only when the aggregate changes, so the device
        status always lists the current set of disconnected sub-devices.
        """
        states = self.get_sub_device_communication_states().values()

        if all(state == CommunicationStatus.ESTABLISHED for state in states):
            aggregate = CommunicationStatus.ESTABLISHED
        elif any(state == CommunicationStatus.NOT_ESTABLISHED for state in states):
            aggregate = CommunicationStatus.NOT_ESTABLISHED
        else:
            aggregate = CommunicationStatus.DISABLED

        with self._communication_state_lock:
            self._communication_state = aggregate
            self._push_communication_state_update(aggregate)

    def _sub_device_tango_error_occurred(
        self, device_name: str, attribute_name: str, reason: str
    ) -> None:
        """Callback triggered by the component manager of the subservient device
        when an error event is received on one of its attribute subscriptions.

        DishManager reports the details of the error on the lastTangoEventError attribute.

        :param device_name: TRL of the device which emitted the error event
        :param attribute_name: name of the attribute the error event was emitted for
        :param reason: the reason reported on the tango error
        """
        self.record_last_tango_event_error((str(time.time()), device_name, attribute_name, reason))

    def _update_connection_state_attribute(
        self, device: str, connection_state: CommunicationStatus
    ):
        """Publish the connection state of a subservient device on the signal bus.

        :param device: name of the subservient device, e.g. "SPFRX"
        :param connection_state: the new connection state
        """
        self._emit_signal(f"{device.lower()}_connection_state", connection_state)

    def _emit_signal(self, signal: str, value: Any) -> None:
        """Emit a value for one of this component manager's signals.

        Does nothing while there is no bus: before DishManager shares its bus, after
        ``cleanup``, or when this component manager is used without a device (unit
        tests). Setting the Signal descriptor would raise RuntimeError in that case.

        :param signal: name of a Signal declared on this class
        :param value: the value to emit
        :raises ValueError: if no Signal with that name is declared on this class
        """
        descriptor = getattr(type(self), signal, None)
        if not isinstance(descriptor, Signal):
            raise ValueError(f"{type(self).__name__} has no signal named {signal!r}")
        bus = self._shared_bus
        if bus is None:
            return
        bus.emit(f"{self.observer_prefix}{descriptor.relative_name}", value)

    def _to_communication_status(self, value: Any) -> Optional[CommunicationStatus]:
        """Convert a connectionState reported by a subservient device to the enum.

        Subservient devices may report the raw integer. A value that is not a
        CommunicationStatus is logged and replaced by None, so that the attribute
        reads as invalid instead of the update failing.
        """
        if value is None:
            return None
        try:
            return CommunicationStatus(value)
        except (ValueError, TypeError):
            self.logger.warning("Ignoring invalid connectionState value: %r", value)
            return None

    def cleanup(self) -> None:
        """Detach from the signal bus.

        Called by ``ComponentManagerMixin.delete_device`` (on device deletion and
        ``Init``) before the bus thread is shut down. Late updates from subservient
        devices then do not queue up on a bus that will never process them.
        """
        self._shared_bus = None

    def _evaluate_wind_speed_averages(self, **computed_averages):
        """Evaluate wind speed averages and trigger auto stow if necessary."""
        auto_wind_stow_enabled = self.component_state.get("autowindstowenabled")

        if auto_wind_stow_enabled:
            # determine if any computed average exceeds its configured threshold
            mean_wind_speed = computed_averages.get("meanwindspeed", -1)
            mean_threshold = self._wind_limits.get("MeanWindSpeedThreshold")
            mean_wind_speed_exceeded = mean_wind_speed > mean_threshold

            wind_gust = computed_averages.get("windgust", -1)
            gust_threshold = self._wind_limits.get("WindGustThreshold")
            wind_gust_exceeded = wind_gust > gust_threshold

            if mean_wind_speed_exceeded or wind_gust_exceeded:
                # trigger stow only once over the duration of an extreme condition
                if not self.wind_stow_active:
                    self._execute_stow_command("WindStow")
                self.wind_stow_active = True
                self.reset_alarm = False
            else:
                self.reset_alarm = True

            if self._wind_stow_callback is not None:
                self._wind_stow_callback(**computed_averages)

        # update the attributes with the computed averages
        self._update_component_state(**computed_averages)

    def _sub_device_communication_state_changed(
        self, device: DishDevice, communication_state: CommunicationStatus
    ):
        """Callback triggered by the component manager when it establishes
        a connection with the underlying (subservient) device.

        Note: This callback is triggered by the component manangers of
        the subservient devices. DishManager reflects this in its connection
        status attributes.
        """
        self.logger.info(
            "Communication state changed on %s device to %s.",
            device.name,
            communication_state.name,
            extra=OPERATOR_TAG,
        )

        # report the communication state of the sub device on the connectionState attribute
        self._update_connection_state_attribute(device.name, communication_state)

        # Recompute dish manager's communication state from all active sub-devices
        self._refresh_communication_state()

        # Recompute the dish manager healthState following an update to the communication state
        self._update_dish_health_state_and_info()

    # pylint: disable=unused-argument, too-many-branches, too-many-locals, too-many-statements
    def _sub_device_component_state_changed(self, device: DishDevice, *args, **kwargs):
        """Callback triggered by the component manager of the
        subservient device for component state changes.

        This aggregates the component values and computes the final value
        which will be reported for the respective attribute. The computed
        value is sent to DishManager's component_state callback which pushes
        a change event on the attribute and updates the internal variable.

        Note: This callback is triggered by the component managers of
        the subservient devices only. DishManager also has its own callback.
        """
        ds_component_state = self.sub_component_managers["DS"].component_state
        spf_component_state = self.sub_component_managers["SPF"].component_state
        spfrx_component_state = self.sub_component_managers["SPFRX"].component_state

        if "powerstate" in kwargs:
            new_power_state = self._state_transition.compute_power_state(
                ds_component_state,
                spf_component_state if not self.is_device_ignored("SPF") else None,
            )
            if new_power_state != self.component_state["powerstate"]:
                self.logger.info(
                    "Updating dish manager powerState to %s.",
                    new_power_state.name,
                    extra=OPERATOR_TAG,
                )
            self._update_component_state(powerstate=new_power_state)

        if "buildstate" in kwargs:
            self._build_state_callback(device, kwargs["buildstate"])

        current_dish_mode = self.component_state["dishmode"]
        # Update dishMode if there are subcomponent driving changes
        if any(
            k in kwargs
            for k in (
                "operatingmode",
                "feedindexermoving",
                "indexerposition",
                "adminmode",
                "powerstate",
            )
        ):
            # Do not compute dish mode if the dish is in MAINTENANCE mode
            if current_dish_mode != DishMode.MAINTENANCE:
                new_dish_mode = self._state_transition.compute_dish_mode(
                    ds_component_state,
                    spfrx_component_state if not self.is_device_ignored("SPFRX") else None,
                    spf_component_state if not self.is_device_ignored("SPF") else None,
                )

                # If the dish is transitioning out of STOW mode, reenable the watchdog timer if
                # the watchdog timeout is set
                if current_dish_mode == DishMode.STOW and new_dish_mode != DishMode.STOW:
                    self._reenable_watchdog_timer()

                if new_dish_mode != current_dish_mode:
                    spf_opmode = (
                        spf_component_state["operatingmode"].name
                        if not self.is_device_ignored("SPF")
                        else "ignored"  # "ControlMode is NO_MONITOR_NO_CONTROL"
                    )
                    spfrx_opmode = (
                        spfrx_component_state["operatingmode"].name
                        if not self.is_device_ignored("SPFRX")
                        else "ignored"  # "ControlMode is NO_MONITOR_NO_CONTROL"
                    )
                    self.logger.info(
                        (
                            "Updating dish manager dishMode to %s. "
                            "Sub-components operatingMode: DS [%s], SPF [%s], SPFRX [%s]."
                        ),
                        new_dish_mode.name,
                        ds_component_state["operatingmode"].name,
                        spf_opmode,
                        spfrx_opmode,
                        extra=OPERATOR_TAG,
                    )
                    self._update_component_state(dishmode=new_dish_mode)

        if "healthstate" in kwargs or "healthinfo" in kwargs:
            self._update_dish_health_state_and_info()

        if "pointingstate" in kwargs:
            pointing_state = ds_component_state["pointingstate"]
            if pointing_state != self.component_state["pointingstate"]:
                self.logger.info(
                    "Updating dish manager pointingState to %s.",
                    pointing_state.name,
                    extra=OPERATOR_TAG,
                )
            self._update_component_state(pointingstate=ds_component_state["pointingstate"])

        if "dscpowerlimitkw" in kwargs:
            dsc_power_limit = ds_component_state["dscpowerlimitkw"]
            self.logger.debug(
                ("Updating dish manager dscPowerLimitKw with: [%s]."),
                dsc_power_limit,
            )
            self._update_component_state(dscpowerlimitkw=ds_component_state["dscpowerlimitkw"])

        if "dscctrlstate" in kwargs:
            dsc_ctrl_state = ds_component_state["dscctrlstate"]
            self.logger.debug(
                ("Updating dish manager dscCtrlState with: [%s]."),
                dsc_ctrl_state,
            )
            self._update_component_state(dscctrlstate=ds_component_state["dscctrlstate"])

        # spf bandInFocus
        if not self.is_device_ignored("SPF") and (
            "indexerposition" in kwargs or "configuredband" in kwargs
        ):
            band_in_focus = self._state_transition.compute_spf_band_in_focus(
                ds_component_state,
                spfrx_component_state if not self.is_device_ignored("SPFRX") else None,
            )
            self.logger.debug("Setting bandInFocus to %s on SPF", band_in_focus)
            # update the bandInFocus of SPF before configuredBand
            spf_component_manager: SPFComponentManager = cast(
                SPFComponentManager, self.sub_component_managers["SPF"]
            )
            try:
                spf_component_manager.write_attribute_value("bandInFocus", band_in_focus)
            except (tango.DevFailed, RuntimeError, faults.StateModelError):
                # this will impact configuredBand calculation on dish manager
                pass
            else:
                spf_component_state["bandinfocus"] = band_in_focus

        # kvalue
        if "kvalue" in kwargs:
            k_value = spfrx_component_state["kvalue"]
            self.logger.debug(
                ("Updating dish manager kvalue with: SPFRX kValue [%s]"),
                k_value,
            )
            self._update_component_state(kvalue=k_value)

        # configuredBand
        if "indexerposition" in kwargs or "bandinfocus" in kwargs or "configuredband" in kwargs:
            configured_band = self._state_transition.compute_configured_band(
                ds_component_state,
                spfrx_component_state if not self.is_device_ignored("SPFRX") else None,
                spf_component_state if not self.is_device_ignored("SPF") else None,
            )
            self.logger.debug(
                (
                    "Updating dish manager configuredBand with: [%s]. "
                    "Sub-component bands DS [%s] SPF [%s] SPFRX [%s]"
                ),
                configured_band,
                getattr(
                    ds_component_state["indexerposition"],
                    "name",
                    ds_component_state["indexerposition"],
                ),
                getattr(
                    spf_component_state["bandinfocus"], "name", spf_component_state["bandinfocus"]
                ),
                getattr(
                    spfrx_component_state["configuredband"],
                    "name",
                    spfrx_component_state["configuredband"],
                ),
            )
            self._update_component_state(configuredband=configured_band)

        # update capturing attribute when SPFRx captures data
        if "datafibercheck" in kwargs:
            data_fiber_check = spfrx_component_state["datafibercheck"]
            self.logger.debug(
                ("Updating dish manager capturing with: SPFRx [%s]"),
                data_fiber_check,
            )
            self._update_component_state(capturing=data_fiber_check)

        # CapabilityStates
        if any(
            k in kwargs
            for k in (
                "operatingmode",
                "feedindexermoving",
                "indexerposition",
                "adminmode",
                "powerstate",
            )
        ):
            cap_state_updates = {}
            for band in ["b1", "b2", "b3", "b4", "b5a", "b5b"]:
                cap_state_name = f"{band}capabilitystate"
                new_state = self._state_transition.compute_capability_state(
                    band,
                    ds_component_state,
                    self.component_state,
                    spfrx_component_state if not self.is_device_ignored("SPFRX") else None,
                    spf_component_state if not self.is_device_ignored("SPF") else None,
                )
                cap_state_updates[cap_state_name] = new_state
            self.logger.debug(
                "Updating dish manager capability states for %s with: [%s]",
                list(cap_state_updates.keys()),
                cap_state_updates,
            )
            self._update_component_state(**cap_state_updates)

        # Update individual CapabilityStates if it changes
        # b5 for SPF
        for band in ["b1", "b2", "b3", "b4", "b5a", "b5b"]:
            cap_state_name = f"{band}capabilitystate"
            if cap_state_name in kwargs:
                new_state = self._state_transition.compute_capability_state(
                    band,
                    ds_component_state,
                    self.component_state,
                    spfrx_component_state if not self.is_device_ignored("SPFRX") else None,
                    spf_component_state if not self.is_device_ignored("SPF") else None,
                )
                self.logger.debug(
                    "Updating dish manager %s with: [%s]",
                    cap_state_name,
                    getattr(new_state, "name", new_state),
                )
                self._update_component_state(**{cap_state_name: new_state})
        # Update the pointing model params if they change
        for band in ["0", "1", "2", "3", "4", "5a", "5b"]:
            pointing_param_name = f"band{band}pointingmodelparams"

            if pointing_param_name in kwargs:
                self.logger.debug(
                    ("Updating dish manager %s with: DS %s [%s]"),
                    pointing_param_name,
                    pointing_param_name,
                    ds_component_state[pointing_param_name],
                )
                self._update_component_state(
                    **{pointing_param_name: ds_component_state[pointing_param_name]}
                )

        # Update attributes that are mapped directly from subservient devices
        attrs = self.direct_mapped_attrs[device]
        cm_state = self.sub_component_managers[device.value].component_state

        pointing_related_attrs = {
            "desiredpointingaz",
            "desiredpointingel",
            "achievedpointing",
            "tracktablecurrentindex",
            "tracktableendindex",
        }

        b5dc_related_attrs = {
            "rfcmplllock",
            "clkphotodiodecurrent",
            "rftemperature",
            "rfcmpsupcbtemperature",
            "hpolrfpowerin",
            "hpolrfpowerout",
            "vpolrfpowerin",
            "vpolrfpowerout",
        }

        enum_attr_mapping = {
            "trackInterpolationMode": TrackInterpolationMode,
            "noiseDiodeMode": NoiseDiodeMode,
        }
        for attr in attrs:
            attr_lower = attr.lower()

            if attr_lower in kwargs:
                new_value = None
                new_value = cm_state[attr_lower]
                mapped_enum = enum_attr_mapping.get(attr)
                new_value = mapped_enum(new_value) if mapped_enum is not None else new_value
                if (
                    attr_lower not in pointing_related_attrs
                    and attr_lower not in b5dc_related_attrs
                ):
                    self.logger.debug(
                        ("Updating dish manager %s with: %s %s [%s]"),
                        attr,
                        device,
                        attr,
                        new_value,
                    )

                self._update_component_state(**{attr_lower: new_value})

        # dscConnectionState attribute: the DS manager's connection to the controller
        if device == DishDevice.DS and "connectionstate" in kwargs:
            dscconnectionstate = self._to_communication_status(kwargs["connectionstate"])
            self.logger.debug(
                "Updating dscconnectionstate with state: %s",
                dscconnectionstate,
            )
            self._emit_signal("dsc_connection_state", dscconnectionstate)

        # b5dcServerConnectionState attribute: the B5DC proxy's connection to the server
        if device == DishDevice.B5DC and "connectionstate" in kwargs:
            b5dcserverconnectionstate = self._to_communication_status(kwargs["connectionstate"])
            self.logger.debug(
                "Updating b5dcServerConnectionState with state: %s",
                b5dcserverconnectionstate,
            )
            self._emit_signal("b5dc_server_connection_state", b5dcserverconnectionstate)

        if "connectionstate" in kwargs:
            self._update_dish_health_state_and_info()

    # ----------------------------------------
    # Command object/ attribute write handlers
    # ----------------------------------------

    def start_communicating(self):
        """Connect to monitored devices and start watchdog timer."""
        self._stop_event.clear()
        # Enable the watchdog timer if configured
        if self.component_state["watchdogtimeout"] > 0:
            self.watchdog_timer.enable(timeout=self.component_state["watchdogtimeout"])

        if self.sub_component_managers:
            for device_name, component_manager in self.sub_component_managers.items():
                if not self.is_device_ignored(device_name):
                    component_manager.start_communicating()

    def stop_communicating(self):
        """Disconnect from monitored devices and stop watchdog timer."""
        # Disable watchdog timer
        self.logger.debug("Disabling the watchdog timer.")
        self.watchdog_timer.disable()
        self._update_component_state(watchdogtimeout=0.0)

        # TODO: update attribute read callbacks to indicate attribute
        # reads cannot be trusted after communication is stopped
        self._stop_event.set()
        if self.sub_component_managers:
            for component_manager in self.sub_component_managers.values():
                component_manager.stop_communicating()

    @last_command_failure_decorator
    def reset_subservient_dev_connections(self, device_name: str) -> Tuple[ResultCode, str]:
        """Reset connections between dish manager and subservient devices."""
        if not device_name:
            err_msg = "device name cannot be an empty string"
            self.logger.error(err_msg, extra=OPERATOR_TAG)
            raise ValueError(err_msg)

        upper_cased_device_name = device_name.upper()
        component_device_names = ["SPF", "SPFRX", "DS", "B5DC"]
        if upper_cased_device_name not in component_device_names:
            err_msg = "Incorrect input, command only accepts SPF, SPFRX, DS, B5DC"
            self.logger.error(err_msg, extra=OPERATOR_TAG)
            raise ValueError(err_msg)

        self.logger.debug("Resetting connection for device [%s].", device_name, extra=OPERATOR_TAG)

        # B5DC proxy connection can be restarted only if monitored
        if upper_cased_device_name == "B5DC" and not self._check_b5dc_active():
            self.logger.warning(
                "Reconnection denied, B5DC device is not monitored", extra=OPERATOR_TAG
            )
            raise ValueError("Reconnection denied, B5DC device is not monitored")

        # The client shouldn't be able to reset connection of ignored devices
        if upper_cased_device_name != "DS" and self.is_device_ignored(upper_cased_device_name):
            self.logger.error(
                "Reconnection denied, device %s is ignored",
                upper_cased_device_name,
                extra=OPERATOR_TAG,
            )
            raise ValueError(
                f"Reconnection denied, device {upper_cased_device_name} is in "
                "NO_MONITOR_NO_CONTROL mode. Set the device control mode to "
                "MONITOR_AND_CONTROL before resetting the connection."
            )

        # Start and stop the communication
        try:
            self.sub_component_managers[upper_cased_device_name].stop_communicating()
            self.sub_component_managers[upper_cased_device_name].start_communicating()
            return ResultCode.OK, "Resetting connection is successful"

        except Exception as excep:
            self.logger.exception(
                "Stop/Start communication command failed !! , err : %s",
                excep,
                extra=OPERATOR_TAG,
            )
            return ResultCode.FAILED, f"Failed to reconnect {upper_cased_device_name}: {excep}"

    def set_spf_control_mode(
        self,
        mode: ControlMode,
        sync: bool = True,
    ) -> None:
        """Set the SPF control mode and update device communication."""
        if mode == self.component_state["spfcontrolmode"]:
            if sync:
                self.logger.warning(
                    "SPF is already in %s. No changes applied.",
                    mode.name,
                    extra=OPERATOR_TAG,
                )
            return
        self._validate_subdevice_control_mode("SPF", mode)

        self.logger.info(
            "Setting SPF control mode to %s.",
            mode.name,
            extra=OPERATOR_TAG,
        )
        self._update_component_state(spfcontrolmode=mode)
        # narrow the SubComponentManagers union, WMS has no configured_control_mode
        spf_cm: SPFComponentManager = cast(SPFComponentManager, self.sub_component_managers["SPF"])
        spf_cm.configured_control_mode = mode

        if mode == ControlMode.NO_MONITOR_NO_CONTROL:
            spf_cm.stop_communicating()
        else:
            spf_cm.start_communicating()

        if sync:
            self.sync_component_states()

    def set_spfrx_control_mode(
        self,
        mode: ControlMode,
        sync: bool = True,
    ) -> None:
        """Set the SPFRx control mode and update device communication."""
        if mode == self.component_state["spfrxcontrolmode"]:
            if sync:
                self.logger.warning(
                    "SPFRx is already in %s. No changes applied.",
                    mode.name,
                    extra=OPERATOR_TAG,
                )
            return
        self._validate_subdevice_control_mode("SPFRX", mode)

        self.logger.info(
            "Setting SPFRx control mode to %s.",
            mode.name,
            extra=OPERATOR_TAG,
        )
        self._update_component_state(spfrxcontrolmode=mode)
        # narrow the SubComponentManagers union, WMS has no configured_control_mode
        spfrx_cm: SPFRxComponentManager = cast(
            SPFRxComponentManager, self.sub_component_managers["SPFRX"]
        )
        spfrx_cm.configured_control_mode = mode

        if mode == ControlMode.NO_MONITOR_NO_CONTROL:
            spfrx_cm.stop_communicating()
        else:
            spfrx_cm.start_communicating()

        if sync:
            self.sync_component_states()

    def set_b5dc_control_mode(self, mode: ControlMode, sync: bool = True):
        """Set the B5DC control mode and update device communication."""
        self._validate_subdevice_control_mode("B5DC", mode)

        if "B5DC" not in self.sub_component_managers:
            self.logger.debug("B5DC device is not monitored, cannot set control mode.")
            return
        if mode == self.component_state["b5dccontrolmode"]:
            if sync:
                self.logger.warning(
                    "B5DC is already in %s. No changes applied.",
                    mode.name,
                    extra=OPERATOR_TAG,
                )
            return

        self.logger.info(
            "Setting B5DC control mode to %s.",
            mode.name,
            extra=OPERATOR_TAG,
        )
        self._update_component_state(b5dccontrolmode=mode)
        # narrow the SubComponentManagers union, WMS has no configured_control_mode
        b5dc_cm: B5DCComponentManager = cast(
            B5DCComponentManager, self.sub_component_managers["B5DC"]
        )
        b5dc_cm.configured_control_mode = mode

        if mode == ControlMode.NO_MONITOR_NO_CONTROL:
            b5dc_cm.stop_communicating()
        else:
            b5dc_cm.start_communicating()

        if sync:
            self.sync_component_states()

    def sync_component_states(self):
        """Sync monitored attributes on component managers with their respective sub devices.

        Clear the monitored attributes of all subservient device component managers,
        then re-read all the monitored attributes from their respective tango device
        to force dishManager to recalculate its attributes.
        """
        self.logger.debug("Syncing component states")
        if self.sub_component_managers:
            for device, component_manager in self.sub_component_managers.items():
                if not isinstance(
                    component_manager, WMSComponentManager
                ) and not self.is_device_ignored(device):
                    component_manager.clear_monitored_attributes()
                    component_manager.update_state_from_monitored_attributes()

    def reapply_pointing_model(
        self,
        band_param_name: str,
        band_name: str,
    ) -> Tuple[ResultCode, str]:
        """Apply pointing model parameters for a given band if they exist and are not all zeros.

        Args:
            band_param_name: The key in component_state for this band.
            band_name: Name/identifier of the band (for logging).

        Returns:
            ResultCode.OK if successful, otherwise ResultCode.FAILED and an error message.

        """
        try:
            values = self.component_state[band_param_name]

            if values:
                self.update_pointing_model_params(band_param_name, values)
                self.logger.info(
                    f"Pointing model for band {band_name} applied successfully", extra=OPERATOR_TAG
                )
            else:
                self.logger.info(
                    f"Skipped applying pointing model for band {band_name} "
                    "due to invalid params: []",
                    extra=OPERATOR_TAG,
                )
            return ResultCode.OK, "Pointing model applied successfully"
        except (tango.DevFailed, ValueError) as err:
            self.logger.error(
                f"Failed to apply pointing model for band {band_name}: {err}", extra=OPERATOR_TAG
            )
            return ResultCode.FAILED, str(err)

    def update_pointing_model_params(self, attr: str, values: list[float]) -> None:
        """Update band pointing model parameters for the given attribute."""
        try:
            if len(values) != BAND_POINTING_MODEL_PARAMS_LENGTH:
                err_msg = (
                    f"Expected {BAND_POINTING_MODEL_PARAMS_LENGTH} arguments but got"
                    f" {len(values)} arg(s)."
                )
                self.logger.error(err_msg)
                raise ValueError(err_msg)
            ds_com_man: DSComponentManager | APComponentManager = cast(
                DSComponentManager | APComponentManager, self.sub_component_managers["DS"]
            )
            ds_com_man.write_attribute_value(attr, values)
        except (tango.DevFailed, RuntimeError, faults.StateModelError):
            raise

    @last_command_failure_decorator
    def track_load_table(
        self, sequence_length: int, table: list[float], load_mode: TrackTableLoadMode
    ) -> Tuple[ResultCode, str]:
        """Load the track table."""
        float_list = [load_mode, sequence_length]
        float_list.extend(table)
        ds_cm: DSComponentManager | APComponentManager = cast(
            DSComponentManager | APComponentManager, self.sub_component_managers["DS"]
        )
        task_status, msg = ds_cm.execute_command("TrackLoadTable", float_list)
        if task_status == TaskStatus.FAILED:
            return ResultCode.FAILED, msg
        return ResultCode.OK, msg

    @last_command_failure_decorator
    @TaskExecutor.task
    def set_standby_lp_mode(
        self,
        progress_callback: ProgressCallbackType,
        task_abort_event: threading.Event,
    ) -> Tuple[ResultCode, str]:
        """Transition the dish to STANDBY_LP mode."""
        command_action = SetStandbyLPModeAction(
            self.logger, self, self.get_action_timeout(), progress_callback=progress_callback
        )
        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg

    @last_command_failure_decorator
    @TaskExecutor.task
    def set_standby_fp_mode(
        self,
        progress_callback: ProgressCallbackType,
        task_abort_event: threading.Event,
    ) -> Tuple[ResultCode, str]:
        """Transition the dish to STANDBY_FP mode."""
        command_action = SetStandbyFPModeAction(
            self.logger, self, self.get_action_timeout(), progress_callback=progress_callback
        )
        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg

    @last_command_failure_decorator
    @TaskExecutor.task
    def set_maintenance_mode(
        self,
        progress_callback: ProgressCallbackType,
        task_abort_event: threading.Event,
    ) -> Tuple[ResultCode, str]:
        """Transition the dish to MAINTENANCE mode."""
        command_action = SetMaintenanceModeAction(
            self.logger,
            self,
            self.get_action_timeout(),
            progress_callback=progress_callback,
        )
        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg

    @last_command_failure_decorator
    @TaskExecutor.task
    def track_cmd(
        self, progress_callback: ProgressCallbackType, task_abort_event: threading.Event
    ) -> Tuple[ResultCode, str]:
        """Track the commanded pointing position."""
        command_action = TrackAction(self.logger, self, progress_callback=progress_callback)
        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg

    @last_command_failure_decorator
    @TaskExecutor.task
    def track_stop_cmd(
        self, progress_callback: ProgressCallbackType, task_abort_event: threading.Event
    ) -> Tuple[ResultCode, str]:
        """Stop tracking."""
        command_action = TrackStopAction(
            self.logger,
            self,
            timeout_s=self.get_action_timeout(),
            progress_callback=progress_callback,
        )
        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg

    @last_command_failure_decorator
    @TaskExecutor.task
    def set_operate_mode(
        self, progress_callback: ProgressCallbackType, task_abort_event: threading.Event
    ) -> Tuple[ResultCode, str]:
        """Fanout commands to subdevices to set operate mode.

        :param progress_callback: progress callback
        :type progress_callback: ProgressCallbackType
        :param task_abort_event: task abort event
        :type task_abort_event: threading.Event
        :return: Result status and message
        :rtype: Tuple[ResultCode, str]
        """
        command_action = SetOperateModeAction(
            self.logger,
            self,
            timeout_s=self.get_action_timeout(),
            progress_callback=progress_callback,
        )
        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg

    @last_command_failure_decorator
    @TaskExecutor.task
    def configure_band_cmd(
        self,
        band: Band,
        synchronise: bool,
        progress_callback: ProgressCallbackType,
        task_abort_event: threading.Event,
    ) -> Tuple[ResultCode, str]:
        """Configure the given band.

        :param band: Selected band
        :type band: Band
        :param synchronise: Passed on to SPFRx
        :type synchronise: bool
        :param progress_callback: progress callback
        :type progress_callback: ProgressCallbackType
        :param task_abort_event: task abort event
        :type task_abort_event: threading.Event
        :return: Result status and message
        :rtype: Tuple[ResultCode, str]
        """
        req_cmd = f"ConfigureBand{int(band)}"
        if band == Band.B5a:
            req_cmd = "ConfigureBand5a"
        if band == Band.B5b:
            req_cmd = "ConfigureBand5b"

        command_action = ConfigureBandActionSequence(
            self.logger,
            self,
            band=band,
            synchronise=synchronise,
            requested_cmd=req_cmd,
            timeout_s=self.get_action_timeout(),
            progress_callback=progress_callback,
        )
        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg

    @last_command_failure_decorator
    @TaskExecutor.task
    def configure_band_six_cmd(
        self,
        progress_callback: ProgressCallbackType,
        task_abort_event: threading.Event,
    ) -> Tuple[ResultCode, str]:
        """Configure band 6. This only set the DSC to indexer postition 7.

        :param progress_callback: progress callback
        :type progress_callback: ProgressCallbackType
        :param task_abort_event: task abort event
        :type task_abort_event: threading.Event
        :return: Result status and message
        :rtype: Tuple[ResultCode, str]
        """
        command_action = ConfigureBand6Action(
            self.logger,
            self,
            timeout_s=self.get_action_timeout(),
            progress_callback=progress_callback,
        )
        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg

    @last_command_failure_decorator
    @TaskExecutor.task
    def configure_band_with_json(
        self,
        data: str,
        progress_callback: ProgressCallbackType,
        task_abort_event: threading.Event,
    ) -> Tuple[ResultCode, str]:
        """Configure frequency band using JSON string.

        :param data: JSON string containing band configuration parameters.
        :type data: str
        :param progress_callback: progress callback
        :type progress_callback: ProgressCallbackType
        :param task_abort_event: threading event to signal task abortion
        :type task_abort_event: threading.Event
        :return: Result status and message
        :rtype: Tuple[ResultCode, str]
        """
        try:
            config_dict = validate_configure_band_input(data)
            data = json.dumps(config_dict)
        except ConfigureBandValidationError as err:
            self.logger.error("Error parsing JSON for configure band command.")
            return ResultCode.FAILED, str(err)
        except ValueError:
            # JSON validation and error handling will be actioned by the SPFRx.
            pass

        command_action = ConfigureBandActionSequence(
            self.logger,
            self,
            data=data,
            requested_cmd="ConfigureBand",
            timeout_s=self.get_action_timeout(),
            progress_callback=progress_callback,
        )

        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg

    def handle_exit_maintenance_mode_transition(self) -> None:
        """Handles state transition from maintenance mode.

        This will set the MaintenanceModeActive property to false and
        recompute the dish mode.
        """
        if self.component_state["dishmode"] != DishMode.MAINTENANCE:
            return

        self.logger.info("Exiting maintenance mode.", extra=OPERATOR_TAG)
        # Set the MaintenanceModeActive property to false
        self._set_maintenance_mode_inactive()
        # Recompute the dish mode
        ds_component_state = self.sub_component_managers["DS"].component_state
        spf_component_state = self.sub_component_managers["SPF"].component_state
        spfrx_component_state = self.sub_component_managers["SPFRX"].component_state
        new_dish_mode = self._state_transition.compute_dish_mode(
            ds_component_state,
            spfrx_component_state if not self.is_device_ignored("SPFRX") else None,
            spf_component_state if not self.is_device_ignored("SPF") else None,
        )
        self.logger.info(
            "Updating dish manager dishmode to %s.", new_dish_mode, extra=OPERATOR_TAG
        )
        # TODO: send this update to the device interface
        # using Signal so that the command is not blocked
        self._update_component_state(dishmode=new_dish_mode)

    @last_command_failure_decorator
    def set_stow_mode(self) -> Tuple[ResultCode, str]:
        """Transition the dish to STOW mode."""
        ds_cm: DSComponentManager | APComponentManager = cast(
            DSComponentManager | APComponentManager, self.sub_component_managers["DS"]
        )
        task_status, msg = ds_cm.execute_command("Stow", None)
        if task_status == TaskStatus.FAILED:
            return ResultCode.FAILED, msg

        return (
            ResultCode.STARTED,
            "Stow called on Dish Structure, monitor achievedPointing and dishmode",
        )

    @last_command_failure_decorator
    @TaskExecutor.task
    def slew(
        self,
        values: list[float],
        progress_callback: ProgressCallbackType,
        task_abort_event: threading.Event,
    ) -> Tuple[ResultCode, str]:
        """Slew the dish."""
        if len(values) != 2:
            return (
                ResultCode.REJECTED,
                f"Expected 2 arguments (az, el) but got {len(values)} arg(s).",
            )

        command_action = SlewAction(
            self.logger,
            self,
            target=values,
            progress_callback=progress_callback,
        )
        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg

    @last_command_failure_decorator
    @TaskExecutor.task
    def track_load_static_off(
        self,
        values: list[float],
        progress_callback: ProgressCallbackType,
        task_abort_event: threading.Event,
    ) -> Tuple[ResultCode, str]:
        """Load the static pointing model offsets."""
        if len(values) != 2:
            return (
                ResultCode.REJECTED,
                f"Expected 2 arguments (off_xel, off_el) but got {len(values)} arg(s).",
            )

        command_action = TrackLoadStaticOffAction(
            self.logger,
            self,
            off_xel=values[0],
            off_el=values[1],
            timeout_s=self.get_action_timeout(),
            progress_callback=progress_callback,
        )
        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg

    @last_command_failure_decorator
    def set_kvalue(self, k_value: float) -> Tuple[ResultCode, str]:
        """Set the k-value on the SPFRx.
        Note that it will only take effect after
        SPFRx has been restarted.
        """
        spfrx_cm: SPFRxComponentManager = cast(
            SPFRxComponentManager, self.sub_component_managers["SPFRX"]
        )
        task_status, msg = spfrx_cm.execute_command("SetKValue", k_value)
        if task_status == TaskStatus.FAILED:
            return ResultCode.FAILED, msg
        return ResultCode.OK, msg

    @last_command_failure_decorator
    @TaskExecutor.task
    def update_tz_data(
        self, progress_callback: ProgressCallbackType, task_abort_event: threading.Event
    ) -> Tuple[ResultCode, str]:
        """Download the latest TZ data file and upload it to SPFRx.

        The URL of the file to download is read from the environment variable named by
        :data:`TZ_DATA_URL_ENV_VAR`. The downloaded file is base64 encoded and forwarded
        to SPFRx via its ``UpdateTZData`` command.
        """
        return self._update_tz_data(
            progress_callback=progress_callback, task_abort_event=task_abort_event
        )

    def _update_tz_data(
        self,
        progress_callback: ProgressCallbackType | None = None,
        task_abort_event: threading.Event | None = None,
    ) -> Tuple[ResultCode, str]:
        """Download the latest TZ data file and upload it to SPFRx.

        The URL of the file to download is read from the environment variable named by
        :data:`TZ_DATA_URL_ENV_VAR`. The downloaded file is base64 encoded and forwarded
        to SPFRx via its ``UpdateTZData`` command.
        """
        if task_abort_event is not None and task_abort_event.is_set():
            if progress_callback is not None:
                progress_callback(progress_info="UpdateTZData was aborted")
            raise TaskAborted()

        if self.is_device_ignored("SPFRX"):
            message = (
                "UpdateTZData rejected. SPFRx is in NO_MONITOR_NO_CONTROL "
                "mode, cannot upload TZ data."
            )
            self.logger.error(message)
            return ResultCode.FAILED, message

        # Read the URL to download the TZ data file from.
        tz_data_url = os.getenv(TZ_DATA_URL_ENV_VAR)
        if not tz_data_url:
            message = (
                f"UpdateTZData failed. Environment variable '{TZ_DATA_URL_ENV_VAR}' is not "
                "set or is empty; cannot determine where to download the TZ data from."
            )
            self.logger.error(message)
            return ResultCode.FAILED, message

        # Download the TZ data file.
        if progress_callback:
            progress_callback(progress_info=f"Downloading TZ data from {tz_data_url}")
        try:
            response = requests.get(tz_data_url, timeout=TZ_DATA_DOWNLOAD_TIMEOUT_S)
            response.raise_for_status()
        except requests.exceptions.RequestException:
            message = f"UpdateTZData failed. Could not download TZ data from {tz_data_url}."
            self.logger.exception(message)
            return ResultCode.FAILED, message

        tz_data_bytes = response.content
        self.logger.info("Downloaded %d bytes of TZ data from %s", len(tz_data_bytes), tz_data_url)

        # base64 encode the downloaded file.
        try:
            encoded_tz_data = base64.b64encode(tz_data_bytes).decode("ascii")
        except (ValueError, TypeError):
            message = "UpdateTZData failed. Could not base64 encode the downloaded TZ data."
            self.logger.exception(message)
            return ResultCode.FAILED, message

        # Forward the encoded TZ data to SPFRx.
        if progress_callback:
            progress_callback(progress_info="Uploading TZ data to SPFRx")
        spfrx_cm: SPFRxComponentManager = cast(
            SPFRxComponentManager, self.sub_component_managers["SPFRX"]
        )
        try:
            task_status, msg = spfrx_cm.execute_command(
                "UpdateTZData", encoded_tz_data, truncate_arg_in_logs=True
            )
        except Exception:  # pylint: disable=broad-except
            message = "UpdateTZData failed. Unexpected error while calling UpdateTZData on SPFRx."
            self.logger.exception(message)
            return ResultCode.FAILED, message

        if task_status == TaskStatus.FAILED:
            message = f"UpdateTZData failed. SPFRx rejected the TZ data upload: {msg}"
            self.logger.error(message)
            return ResultCode.FAILED, message

        message = "UpdateTZData completed. TZ data successfully uploaded to SPFRx."
        self.logger.info(message)

        if progress_callback:
            progress_callback(progress_info=message)
        return ResultCode.OK, message

    @last_command_failure_decorator
    def apply_pointing_model(self, json_object) -> Tuple[ResultCode, str]:
        """Updates a band's coefficient parameters with a given JSON input.
        Note, all 18 coefficients need to be present in the JSON object,the Dish ID
        should be correct, the appropriate unit should be present and coefficient values
        should be in range. Each time the command is called all parameters will get
        updated not just the ones that have been modified.
        """
        # A list of expected coefficients (The order in which they are written)
        min_value = -2000
        max_value = 2000
        expected_coefficients = {
            "IA": {"unit": "arcsec"},
            "CA": {"unit": "arcsec"},
            "NPAE": {"unit": "arcsec"},
            "AN": {"unit": "arcsec"},
            "AN0": {"unit": "arcsec"},
            "AW": {"unit": "arcsec"},
            "AW0": {"unit": "arcsec"},
            "ACEC": {"unit": "arcsec"},
            "ACES": {"unit": "arcsec"},
            "ABA": {"unit": "arcsec"},
            "ABphi": {"unit": "deg"},
            "IE": {"unit": "arcsec"},
            "ECEC": {"unit": "arcsec"},
            "ECES": {"unit": "arcsec"},
            "HECE4": {"unit": "arcsec"},
            "HESE4": {"unit": "arcsec"},
            "HECE8": {"unit": "arcsec"},
            "HESE8": {"unit": "arcsec"},
        }

        ds_cm: DSComponentManager | APComponentManager = cast(
            DSComponentManager | APComponentManager, self.sub_component_managers["DS"]
        )
        coeff_keys = []
        band_coeffs_values = []
        result_code = ResultCode.REJECTED
        message = "Unknown error."

        # Process the JSON data
        try:
            data = json.loads(json_object)
        except json.JSONDecodeError as err:
            self.logger.exception("Invalid json supplied")
            message = str(err)
            return result_code, message

        # Validate the Dish ID
        antenna_id = data.get("antenna")
        dish_id = self.tango_device_name.split("/")[-1]

        if dish_id != antenna_id:
            self.logger.debug(
                "Command rejected. The Dish id %s and the Antenna's value %s are not equal.",
                dish_id,
                antenna_id,
            )
            message = (
                f"Command rejected. The Dish id {dish_id} and the Antenna's "
                f"value {antenna_id} are not equal."
            )
            return result_code, message

        # Validate the coefficients
        coefficients = data.get("coefficients", {})
        coeff_keys = coefficients.keys()

        # Verify that all expected coefficients are available
        if set(coeff_keys) != set(expected_coefficients.keys()):
            self.logger.debug(
                "Coefficients are missing. The coefficients found in the JSON object were %s.",
                coeff_keys,
            )
            message = (
                "Coefficients are missing. The coefficients found in the JSON object "
                f"were {list(coeff_keys)}"
            )
            return result_code, message

        # Reorder `coeff_keys` to match the order in `expected_coefficients`
        expected_coeff_keys = list(expected_coefficients.keys())
        expected_coeff_units = [
            expected_coefficients[coeff]["unit"] for coeff in expected_coeff_keys
        ]

        self.logger.debug(f"All 18 coefficients {coeff_keys} are present.")

        # Get all coefficient values
        for key, expected_unit in zip(expected_coeff_keys, expected_coeff_units):
            value = coefficients[key].get("value")
            unit = coefficients[key].get("units")

            min_value, max_value = (0, 360) if key == "ABphi" else (-2000, 2000)
            # Check if value is None
            if value is not None:
                if not min_value <= value <= max_value:
                    self.logger.debug(
                        "Value %s for key '%s' is out of range [%s, %s]",
                        value,
                        key,
                        min_value,
                        max_value,
                    )
                    message = (
                        f"Value {value} for key '{key}' is out of range [{min_value}, {max_value}]"
                    )
                    return result_code, message
            else:
                message = f"Missing 'value' for key '{key}'."
                self.logger.debug(message)
                return result_code, message

            # Check if unit is None
            if unit is not None:
                if unit.strip().lower() != expected_unit.strip().lower():
                    self.logger.debug(
                        "Unit %s for key '%s' is not correct. It should be %s",
                        unit,
                        key,
                        expected_unit,
                    )
                    message = (
                        f"Unit {unit} for key '{key}' is not correct. It should be {expected_unit}"
                    )
                    return result_code, message

                band_coeffs_values.append(value)
            else:
                message = f"Missing 'units' for key '{key}'."
                self.logger.debug(message)
                return result_code, message

        # Extract the band's value after the underscore
        band_value = data.get("band").split("_")[-1]

        # Write to the appropriate band
        band_map = {
            "0": "band0PointingModelParams",
            "1": "band1PointingModelParams",
            "2": "band2PointingModelParams",
            "3": "band3PointingModelParams",
            "4": "band4PointingModelParams",
            "5a": "band5aPointingModelParams",
            "5b": "band5bPointingModelParams",
        }

        attribute_name = band_map.get(band_value)
        if attribute_name is None:
            self.logger.debug("Unsupported Band: b%s", band_value)
            message = f"Unsupported Band: b{band_value}"
            return result_code, message

        try:
            ds_cm.write_attribute_value(attribute_name, band_coeffs_values)
            result_code = ResultCode.OK
            message = (
                f"Successfully wrote the following values {coefficients} "
                f"to band {band_value} on DS"
            )
        except (tango.DevFailed, RuntimeError, faults.StateModelError) as err:
            result_code = ResultCode.FAILED
            message = str(err)

        return result_code, message

    def set_track_interpolation_mode(self, interpolation_mode) -> Tuple[ResultCode, str]:
        """Set the trackInterpolationMode on the DS or AP Manager."""
        ds_cm: DSComponentManager | APComponentManager = cast(
            DSComponentManager | APComponentManager, self.sub_component_managers["DS"]
        )
        try:
            ds_cm.write_attribute_value("trackInterpolationMode", interpolation_mode)
            self.logger.debug("Successfully updated trackInterpolationMode on DSManager.")
        except (tango.DevFailed, RuntimeError, faults.StateModelError):
            raise
        return (ResultCode.OK, "Successfully updated trackInterpolationMode on DSManager")

    def set_noise_diode_mode(self, noise_diode_mode) -> Tuple[ResultCode, str]:
        """Set the noiseDiodeMode on the SPFRx."""
        spfrx_cm: SPFRxComponentManager = cast(
            SPFRxComponentManager, self.sub_component_managers["SPFRX"]
        )
        try:
            spfrx_cm.write_attribute_value("noiseDiodeMode", noise_diode_mode)
            self.logger.debug("Successfully updated noiseDiodeMode on SPFRx.")
        except (tango.DevFailed, RuntimeError, faults.StateModelError):
            raise
        return (ResultCode.OK, "Successfully updated noiseDiodeMode on SPFRx")

    def set_periodic_noise_diode_pars(self, values) -> Tuple[ResultCode, str]:
        """Set the periodicNoiseDiodePars on the SPFRx."""
        if len(values) != 3:
            raise ValueError(
                f"Expected value of length 3 but got {len(values)}.",
            )

        spfrx_operating_mode = self.sub_component_managers["SPFRX"].component_state[
            "operatingmode"
        ]

        if spfrx_operating_mode == SPFRxOperatingMode.STANDBY:
            spfrx_cm: SPFRxComponentManager = cast(
                SPFRxComponentManager, self.sub_component_managers["SPFRX"]
            )
            try:
                spfrx_cm.write_attribute_value("periodicNoiseDiodePars", values)
                self.logger.debug("Successfully updated periodicNoiseDiodePars on SPFRx.")
            except (tango.DevFailed, RuntimeError, faults.StateModelError):
                raise
        else:
            raise AssertionError(
                "Cannot write to periodicNoiseDiodePars."
                " Device is not in STANDBY state."
                f" Current state: {spfrx_operating_mode.name}"
            )

        return (ResultCode.OK, "Successfully updated periodicNoiseDiodePars on SPFRx")

    def set_pseudo_random_noise_diode_pars(self, values) -> Tuple[ResultCode, str]:
        """Set the pseudoRandomNoiseDiodePars on the SPFRx."""
        if len(values) != 3:
            raise ValueError(
                f"Expected value of length 3 but got {len(values)}.",
            )

        spfrx_operating_mode = self.sub_component_managers["SPFRX"].component_state[
            "operatingmode"
        ]

        if spfrx_operating_mode == SPFRxOperatingMode.STANDBY:
            spfrx_cm: SPFRxComponentManager = cast(
                SPFRxComponentManager, self.sub_component_managers["SPFRX"]
            )
            try:
                spfrx_cm.write_attribute_value("pseudoRandomNoiseDiodePars", values)
                self.logger.debug("Successfully updated pseudoRandomNoiseDiodePars on SPFRx.")
            except (tango.DevFailed, RuntimeError, faults.StateModelError):
                raise
        else:
            raise AssertionError(
                "Cannot write to pseudoRandomNoiseDiodePars."
                " Device is not in STANDBY state."
                f" Current state: {spfrx_operating_mode.name}"
            )

        return (ResultCode.OK, "Successfully updated pseudoRandomNoiseDiodePars on SPFRx")

    def set_dsc_power_limit_kw(self, power_limit: float) -> Tuple[ResultCode, str]:
        """Set the DSC Power Limit kW on the DS or AP Manager."""
        ds_cm: DSComponentManager | APComponentManager = cast(
            DSComponentManager | APComponentManager, self.sub_component_managers["DS"]
        )
        try:
            ds_cm.write_attribute_value("dscPowerLimitKw", power_limit)
            self.logger.debug("Successfully updated dscPowerLimitKw on DS.")
            self._update_component_state(dscpowerlimitkw=power_limit)
        except (tango.DevFailed, RuntimeError, faults.StateModelError):
            raise
        return (ResultCode.OK, "Successfully updated dscPowerLimitKw on DS")

    @last_command_failure_decorator
    def reset_track_table(self) -> Tuple[ResultCode, List[float] | str]:
        """Reset the track table."""
        self.logger.debug("Resetting the programTrackTable")
        timestamp = (
            self.get_current_tai_offset_from_dsc_with_manual_fallback() + 5
        )  # add 5 seconds lead time
        # use abitrary constant values for az, el but within the mechanical limits
        sequence_length = 5
        reset_point = [timestamp, 0.0, 50.0] * sequence_length
        load_mode = TrackTableLoadMode.RESET

        result_code, msg = self.track_load_table(sequence_length, reset_point, load_mode)
        if result_code == ResultCode.FAILED:
            self.logger.debug(
                "Failed to reset programTrackTable with message: %s",
                msg,
            )
            return (result_code, msg)
        return (result_code, reset_point)

    @last_command_failure_decorator
    def set_h_pol_attenuation(self, value: int) -> Tuple[ResultCode, str]:
        """Update HPolAttenuation on B5DC."""
        if not self._check_b5dc_active():
            return (
                ResultCode.REJECTED,
                "Cannot set attenuation. Monitoring and control not set up for B5DC device.",
            )

        b5dc_cm: B5DCComponentManager = cast(
            B5DCComponentManager, self.sub_component_managers["B5DC"]
        )
        task_status, msg = b5dc_cm.execute_command("SetHPolAttenuation", value)
        if task_status == TaskStatus.FAILED:
            return (ResultCode.FAILED, msg)
        return (ResultCode.OK, "Successfully updated HPolAttenuation on the B5DC proxy.")

    @last_command_failure_decorator
    def set_v_pol_attenuation(self, value: int) -> Tuple[ResultCode, str]:
        """Update VPolAttenuation on B5DC."""
        if not self._check_b5dc_active():
            return (
                ResultCode.REJECTED,
                "Cannot set attenuation. Monitoring and control not set up for B5DC device.",
            )

        b5dc_cm: B5DCComponentManager = cast(
            B5DCComponentManager, self.sub_component_managers["B5DC"]
        )
        task_status, msg = b5dc_cm.execute_command("SetVPolAttenuation", value)
        if task_status == TaskStatus.FAILED:
            return (ResultCode.FAILED, msg)
        return (ResultCode.OK, "Successfully updated VPolAttenuation on the B5DC proxy.")

    @last_command_failure_decorator
    def set_frequency(self, value: int) -> Tuple[ResultCode, str]:
        """Update Frequency on B5DC."""
        if not self._check_b5dc_active():
            return (
                ResultCode.REJECTED,
                "Cannot set frequency. Monitoring and control not set up for B5DC device.",
            )

        b5dc_cm: B5DCComponentManager = cast(
            B5DCComponentManager, self.sub_component_managers["B5DC"]
        )
        task_status, msg = b5dc_cm.execute_command("SetFrequency", value)
        if task_status == TaskStatus.FAILED:
            return (ResultCode.FAILED, msg)
        return (ResultCode.OK, "Successfully updated Frequency on the B5DC proxy.")

    @last_command_failure_decorator
    @TaskExecutor.task
    def interlock_acknowledge(
        self,
        progress_callback: ProgressCallbackType,
        task_abort_event: threading.Event,
    ) -> Tuple[ResultCode, str]:
        """Acknowledge the interlock on the DSC."""
        command_action = InterlockAckAction(
            self.logger,
            self,
            timeout_s=self.get_action_timeout(),
            progress_callback=progress_callback,
        )
        result_code, msg = command_action.execute(task_abort_event)
        return result_code, msg
