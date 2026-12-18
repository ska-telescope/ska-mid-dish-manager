"""This module implements the dish manager device for DishLMC.

It exposes the attributes and commands which control the dish
and the subservient devices
"""

import json
import logging
import time
import weakref
from datetime import datetime
from functools import partial, reduce
from typing import Any, Literal, cast, override

from ska_control_model import CommunicationStatus, HealthState, ResultCode, TaskStatus
from ska_control_model.future import ControlMode
from ska_mid_dish_dcp_lib.device.b5dc_device_mappings import (
    B5dcPllState,
)
from ska_tango_base import faults
from ska_tango_base.future import (
    AbortCallbackAggregator,
    ComponentManagerMixin,
    ControllerInterface,
    ControlModeMixin,
)
from ska_tango_base.long_running_commands import LRCMixin
from ska_tango_base.software_bus import Signal, attribute_from_signal
from ska_tango_base.type_hints import DevVarLongStringArrayType, TaskCallbackType, TaskFunctionType
from tango import (
    AttrQuality,
    AttrWriteType,
    AutoTangoMonitor,
    DevState,
    DevULong,
    DevVarStringArray,
    DispLevel,
    InfoIt,
)
from tango.server import attribute, command, device_property, run

from ska_mid_dish_manager.component_managers.ap_manager_cm import APComponentManager
from ska_mid_dish_manager.component_managers.dish_manager_cm import DishManagerComponentManager
from ska_mid_dish_manager.models.abort_sequence_command_handler import AbortSequenceCommandHandler
from ska_mid_dish_manager.models.constants import (
    BAND_POINTING_MODEL_PARAMS_LENGTH,
    DEFAULT_ACTION_TIMEOUT_S,
    DEFAULT_DISH_ID,
    DEFAULT_DS_MANAGER_TRL,
    DEFAULT_SPFC_TRL,
    DEFAULT_SPFRX_TRL,
    DEFAULT_WATCHDOG_TIMEOUT,
    DSC_MAX_POWER_LIMIT_KW,
    DSC_MIN_POWER_LIMIT_KW,
    MEAN_WIND_SPEED_THRESHOLD_MPS,
    OPERATOR_TAG,
    WIND_GUST_THRESHOLD_MPS,
)
from ska_mid_dish_manager.models.dish_enums import (
    Band,
    CapabilityStates,
    DishDevice,
    DishMode,
    DscCmdAuthType,
    DscCtrlState,
    NoiseDiodeMode,
    PointingState,
    PowerState,
    SPFHealthState,
    TrackInterpolationMode,
    TrackProgramMode,
    TrackTableLoadMode,
)
from ska_mid_dish_manager.models.dish_mode_model import CommandNotAllowedError, DishModeModel
from ska_mid_dish_manager.release import ReleaseInfo
from ska_mid_dish_manager.utils.decorators import (
    controlled_write,
    fast_command,
    log_tango_attr_write,
    log_tango_command,
    record_command,
    slow_command,
    time_tango_write,
)
from ska_mid_dish_manager.utils.input_validation import (
    TrackLoadTableFormatting,
    TrackTableTimestampError,
)
from ska_mid_dish_manager.utils.schedulers import WatchdogTimerInactiveError

# Used for input validation. Input samples to tracktable that is less that
# TRACK_LOAD_FUTURE_THRESHOLD_SEC in the future are logged
TRACK_LOAD_FUTURE_THRESHOLD_SEC = 5
FINAL_TASK_STATUSES = [
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.ABORTED,
    TaskStatus.REJECTED,
]


class DishManager(
    LRCMixin,
    ComponentManagerMixin[DishManagerComponentManager],
    ControlModeMixin,
    ControllerInterface,
):
    """The Dish Manager of the Dish LMC subsystem."""

    # Access instances for debugging
    instances = weakref.WeakValueDictionary()

    # -----------------
    # Device Properties
    # -----------------
    # these values will be overwritten by values in
    # /charts/ska-mid-dish-manager/data in k8s deployment

    # On Dish Manager instatiation, both the DS and AP FQDNs will be evaluated.
    # The subcomponent manager for the configured FQDN will be created. If both FQDNs
    # are configured dish manager instantiation will fail. Set the FQDN to an empty string
    # to disable the unwanted dish structure type
    DSDeviceFqdn = device_property(
        dtype=str,
        doc="The TRL of the SKA Dish Structure Manager instance to control and monitor.",
        default_value="",
    )
    APManagerDeviceFqdn = device_property(
        dtype=str,
        doc="The TRL of the AP Manager instance to control and monitor.",
        default_value="",
    )

    SPFDeviceFqdn = device_property(dtype=str, default_value=DEFAULT_SPFC_TRL)
    SPFRxDeviceFqdn = device_property(dtype=str, default_value=DEFAULT_SPFRX_TRL)

    # B5DC device is not monitored by default, so default value is empty string
    B5DCDeviceFqdn = device_property(dtype=str, default_value="")
    DishId = device_property(dtype=str, default_value=DEFAULT_DISH_ID)
    DefaultWatchdogTimeout = device_property(dtype=float, default_value=DEFAULT_WATCHDOG_TIMEOUT)
    # wms device names (e.g. ska-mid/weather-monitoring/1) to connect to
    WMSDeviceNames = device_property(dtype=DevVarStringArray, default_value=[])
    MeanWindSpeedThreshold = device_property(
        dtype=float,
        doc="Threshold value for mean wind speed (in m/s) used to trigger stow.",
        default_value=MEAN_WIND_SPEED_THRESHOLD_MPS,
    )
    WindGustThreshold = device_property(
        dtype=float,
        doc="Threshold value for wind gust speed (in m/s) used to trigger stow.",
        default_value=WIND_GUST_THRESHOLD_MPS,
    )
    DefaultActionTimeoutSeconds = device_property(
        dtype=float,
        doc="The default timeout value (in seconds) for each fanned out action.",
        default_value=DEFAULT_ACTION_TIMEOUT_S,
    )

    # attrs enqueued on the shared bus.
    _last_command_invoked = Signal[tuple[str, str]](initial_value=("0.0", ""))
    _last_commanded_mode = Signal[tuple[str, str]](initial_value=("0.0", ""))
    _last_command_failure = Signal[tuple[str, str, str]](initial_value=("0.0", "", ""))
    _last_tango_event_error = Signal[tuple[str, str, str, str]](initial_value=("0.0", "", "", ""))
    _last_commanded_pointing_params = Signal[str](initial_value="")

    @override
    def init_device(self):
        """Initialize the device attributes and properties."""
        super().init_device()

        # Initialize all device attributes
        self._achieved_pointing_az = [0.0, 0.0]
        self._achieved_pointing_el = [0.0, 0.0]
        self._azimuth_over_wrap = False
        self._band5a_pointing_model_params = []
        self._band5b_pointing_model_params = []
        self._band1_sampler_frequency = 0.0
        self._band2_sampler_frequency = 0.0
        self._band3_sampler_frequency = 0.0
        self._band4_sampler_frequency = 0.0
        self._band5a_sampler_frequency = 0.0
        self._band5b_sampler_frequency = 0.0
        self._configure_target_lock = []
        self._dsh_max_short_term_power = 13.5
        self._dsh_power_curtailment = True
        self._pointing_buffer_size = 0
        self._poly_track = []
        self._power_state = PowerState.LOW
        self._program_track_table = []
        self._track_interpolation_mode = TrackInterpolationMode.SPLINE
        self._track_program_mode = TrackProgramMode.TABLEA
        self._track_table_load_mode = TrackTableLoadMode.APPEND
        self._release_info = ReleaseInfo(
            ds_manager_address=(
                self.DSDeviceFqdn or self.APManagerDeviceFqdn or DEFAULT_DS_MANAGER_TRL
            ),
            spfc_address=self.SPFDeviceFqdn,
            spfrx_address=self.SPFRxDeviceFqdn,
            b5dc_address=self.B5DCDeviceFqdn,
        )
        self._build_state = self._release_info.get_build_state()
        self._version_id = self._release_info.get_dish_manager_release_version()
        self._action_timeout_seconds = DEFAULT_ACTION_TIMEOUT_S
        self._scan_id = ""
        self._dish_mode_model = DishModeModel()

        self._component_state_attr_map = {
            "dishmode": "dishMode",
            "powerstate": "powerState",
            "pointingstate": "pointingState",
            "configuredband": "configuredBand",
            "achievedtargetlock": "achievedTargetLock",
            "dsccmdauth": "dscCmdAuth",
            "configuretargetlock": "configureTargetLock",
            "b1capabilitystate": "b1CapabilityState",
            "b2capabilitystate": "b2CapabilityState",
            "b3capabilitystate": "b3CapabilityState",
            "b4capabilitystate": "b4CapabilityState",
            "b5acapabilitystate": "b5aCapabilityState",
            "b5bcapabilitystate": "b5bCapabilityState",
            "desiredpointingaz": "desiredPointingAz",
            "desiredpointingel": "desiredPointingEl",
            "achievedpointing": "achievedPointing",
            "band0pointingmodelparams": "band0PointingModelParams",
            "band1pointingmodelparams": "band1PointingModelParams",
            "band2pointingmodelparams": "band2PointingModelParams",
            "band3pointingmodelparams": "band3PointingModelParams",
            "band4pointingmodelparams": "band4PointingModelParams",
            "band5apointingmodelparams": "band5aPointingModelParams",
            "band5bpointingmodelparams": "band5bPointingModelParams",
            "attenuation1polhx": "attenuation1PolHX",
            "attenuation1polvy": "attenuation1PolVY",
            "attenuation2polhx": "attenuation2PolHX",
            "attenuation2polvy": "attenuation2PolVY",
            "attenuationpolhx": "attenuationPolHX",
            "attenuationpolvy": "attenuationPolVY",
            "kvalue": "kValue",
            "trackinterpolationmode": "trackInterpolationMode",
            "spfcontrolmode": "spfControlMode",
            "spfrxcontrolmode": "spfrxControlMode",
            "b5dccontrolmode": "b5dcControlMode",
            "spfconnectionstate": "spfConnectionState",
            "spfrxconnectionstate": "spfrxConnectionState",
            "dsconnectionstate": "dsConnectionState",
            "wmsconnectionstate": "wmsConnectionState",
            "b5dcconnectionstate": "b5dcConnectionState",
            "dscconnectionstate": "dscConnectionState",
            "b5dcserverconnectionstate": "b5dcServerConnectionState",
            "noisediodemode": "noiseDiodeMode",
            "periodicnoisediodepars": "periodicNoiseDiodePars",
            "pseudorandomnoisediodepars": "pseudoRandomNoiseDiodePars",
            "isklocked": "isKLocked",
            "spectralinversion": "spectralInversion",
            "actstaticoffsetvaluexel": "actStaticOffsetValueXel",
            "actstaticoffsetvalueel": "actStaticOffsetValueEl",
            "dscpowerlimitkw": "dscPowerLimitKw",
            "tracktablecurrentindex": "trackTableCurrentIndex",
            "tracktableendindex": "trackTableEndIndex",
            "lastwatchdogreset": "lastWatchdogReset",
            "watchdogtimeout": "watchdogTimeout",
            "meanwindspeed": "meanWindSpeed",
            "windgust": "windGust",
            "autowindstowenabled": "autoWindStowEnabled",
            "dscctrlstate": "dscCtrlState",
            "actiontimeoutseconds": "actionTimeoutSeconds",
            "b1lnahpowerstate": "b1LnaHPowerState",
            "b2lnahpowerstate": "b2LnaHPowerState",
            "b1lnavpowerstate": "b1LnaVPowerState",
            "b2lnavpowerstate": "b2LnaVPowerState",
            "b3lnapowerstate": "b3LnaPowerState",
            "b4lnapowerstate": "b4LnaPowerState",
            "b5alnapowerstate": "b5aLnaPowerState",
            "b5blnapowerstate": "b5bLnaPowerState",
            "rfcmfrequency": "rfcmFrequency",
            "rfcmplllock": "rfcmPllLock",
            "rfcmhattenuation": "rfcmHAttenuation",
            "rfcmvattenuation": "rfcmVAttenuation",
            "clkphotodiodecurrent": "clkPhotodiodeCurrent",
            "hpolrfpowerin": "hPolRfPowerIn",
            "vpolrfpowerin": "vPolRfPowerIn",
            "hpolrfpowerout": "hPolRfPowerOut",
            "vpolrfpowerout": "vPolRfPowerOut",
            "rftemperature": "rfTemperature",
            "rfcmpsupcbtemperature": "rfcmPsuPcbTemperature",
            "dscerrorstatus": "dscErrorStatuses",
            "dscwarningstatus": "dscWarningStatuses",
            "dscsafetystatus": "dscSafetyStatuses",
            "b1healthstate": "spfcB1HealthState",
            "b2healthstate": "spfcB2HealthState",
            "b345healthstate": "spfcB345HealthState",
        }
        for attr in self._component_state_attr_map.values():
            self.set_change_event(attr, True, False)
            self.set_archive_event(attr, True, False)
            # Manual push but allow filtering of alarms based on configured thresholds
            self.set_alarm_event(attr, True, True)

        # Configure events for base class attributes
        for attr in (
            "buildState",
            "versionId",
            "loggingLevel",
            "loggingTargets",
            "elementLoggerAddress",
            "elementAlarmAddress",
            "elementTelStateAddress",
            "elementDatabaseAddress",
        ):
            try:
                self.set_change_event(attr, True, False)
                self.set_archive_event(attr, True, False)
                self.set_alarm_event(attr, True, True)
            except Exception:
                pass

        # Configure events for attributes not pushed through callbacks updates
        for attr in (
            "maxCapabilities",
            "availableCapabilities",
            "azimuthOverWrap",
            "band1SamplerFrequency",
            "band2SamplerFrequency",
            "band3SamplerFrequency",
            "band4SamplerFrequency",
            "band5aSamplerFrequency",
            "band5bSamplerFrequency",
            "capturing",
            "scanID",
            "dshMaxShortTermPower",
            "dshPowerCurtailment",
            "noiseDiodeConfig",
            "programTrackTable",
            "pointingBufferSize",
            "polyTrack",
            "trackProgramMode",
            "trackTableLoadMode",
        ):
            self.set_change_event(attr, True, False)
            self.set_archive_event(attr, True, False)
            self.set_alarm_event(attr, True, True)

        # Try to connect to DB and update memorized attributes if TANGO_HOST is set
        self.component_manager.try_update_memorized_attributes_from_db()

        # NOTE This is intended to be used as a temporary measure until the APManager
        # exposes and/or applies logic behind the listed attrs
        self._invalidate_ap_manager_linked_attrs()

        # Register device instance and continue initialization
        self.instances[self.get_name()] = self
        self.init_completed()
        self.logger.info("Device Initialization: Complete", extra=OPERATOR_TAG)

    def _record_command(self, command_name: str, record_mode: bool = False) -> None:
        """Record the last command invoked and, optionally, the last commanded mode.

        Used by the component manager for commands it triggers itself (e.g. WindStow,
        HeartbeatStow). Tango commands are recorded by the `record_command` decorator.

        :param command_name: the name of the command (or trigger source) to record
        :param record_mode: if True also record it as the last commanded mode
        """
        command_and_time = (str(time.time()), command_name)
        self._last_command_invoked = command_and_time
        if record_mode:
            self._last_commanded_mode = command_and_time

    def _update_last_tango_event_error(
        self, timestamp: str, device_name: str, attribute_name: str, reason: str
    ) -> None:
        """Update the last tango event error signal."""
        self._last_tango_event_error = (timestamp, device_name, attribute_name, reason)

    @override
    def delete_device(self):
        """Override delete_device to stop communication with sub-devices before deletion."""
        self.logger.info(
            "DishManager device is being deleted. Stopping communication with sub-devices.",
            extra=OPERATOR_TAG,
        )
        self.component_manager.stop_communicating()

        super().delete_device()

    @override
    def start_monitoring_component(self) -> None:
        self.logger.info("Starting component monitoring.")
        self.component_manager.start_communicating()

    @override
    def stop_monitoring_component(self) -> None:
        self.logger.info("Stopping component monitoring.")
        self.component_manager.stop_communicating()

    @override
    def _on_unhandled_exception(self, exception: Exception) -> None:
        """Do something when a task raises an unhandled exception.

        :param exception: the unhandled exception that was caught.
        """
        # TODO: what more should happen here
        self.logger.error("Unhandled exception occurred during task execution: %s", str(exception))

    def execute_AbortScan(self) -> DevVarLongStringArrayType:
        """Execute the AbortScan command.

        Cancels all queued and running long running commands. Then, unless the dish is in
        MAINTENANCE mode or controlMode is not MONITOR_AND_CONTROL, it runs the abort sequence
        (stopping dish movement and transitioning to STANDBY_FP) once the cancellation completes.
        The command completes when all of its work is done. Only one AbortScan can run at a time.

        :return: ResultCode.STARTED and the command ID, or ResultCode.REJECTED if an
            AbortScan is already in progress.
        """
        if self.component_manager.abort_sequence_in_progress:
            return ([ResultCode.REJECTED], ["AbortScan already in progress."])

        command_id, task_callback = self.allocate_lrc("AbortScan")
        self.component_manager.abort_sequence_in_progress = True

        # clear the flag once the whole AbortScan has finished, whatever the outcome
        def abort_scan_task_callback(**kwargs: Any) -> None:
            try:
                task_callback(**kwargs)
            finally:
                if kwargs.get("status") in FINAL_TASK_STATUSES:
                    self.component_manager.abort_sequence_in_progress = False

        aggregator = AbortCallbackAggregator(cast(TaskCallbackType, abort_scan_task_callback))

        if self.component_manager.component_state.get("dishmode") == DishMode.MAINTENANCE:
            self.logger.info("Dish is in MAINTENANCE mode: AbortScan will only cancel LRCs.")
            abort_lrc_callback = aggregator.new_callback()
        elif self._control_mode != ControlMode.MONITOR_AND_CONTROL:
            self.logger.info(
                "controlMode is %s: AbortScan will only cancel LRCs.",
                ControlMode(self._control_mode).name,
            )
            abort_lrc_callback = aggregator.new_callback()
        else:
            abort_sequence_callback = aggregator.new_callback()

            def commence_abort_sequence() -> None:
                abort_sequence_handler = AbortSequenceCommandHandler(self.component_manager)
                status, message = self.task_executor.submit(
                    abort_sequence_handler.complete_abort_sequence,
                    task_callback=abort_sequence_callback,
                )
                if status == TaskStatus.REJECTED:
                    abort_sequence_callback(
                        status=TaskStatus.REJECTED, result=(ResultCode.REJECTED, message)
                    )

            abort_lrc_callback = aggregator.new_callback(on_completed=commence_abort_sequence)

        try:
            status, _ = self.schedule_abort_task(abort_lrc_callback)
        except Exception:
            self.component_manager.abort_sequence_in_progress = False
            raise
        assert status == TaskStatus.IN_PROGRESS
        return ([ResultCode.STARTED], [command_id])

    def _record_last_command_failure(self, failure: tuple[str, str, str]) -> None:
        """Publish the latest command failure through the device signal."""
        self._last_command_failure = failure

    def is_command_allowed(self, command_name: str, check_dish_mode: bool = True) -> bool:
        """Check whether a long running command is allowed in the current state of the dish.

        :param command_name: Name of the Tango command to check.
        :param check_dish_mode: Whether to check the command against the dish mode model.
            False for commands the model has no rule for; the controlMode and abort checks
            always apply.

        :raises StateModelError: If control is disabled.
        :raises CommandNotAllowedError: If the abort sequence is in progress, or the dish mode
            model does not allow the command (including commands it has no rule for).
        :raises ValueError: If the dish mode is unknown to the model.

        :return: True if the command is allowed.
        """
        try:
            self.check_component_controlled()
            if self.component_manager.abort_sequence_in_progress:
                raise CommandNotAllowedError(
                    f"{command_name} not allowed while the abort sequence is in progress."
                )
            if not check_dish_mode:
                return True
            return self._dish_mode_model.is_command_allowed(
                command_name, component_state=self.component_manager.component_state
            )
        except (faults.StateModelError, CommandNotAllowedError, ValueError) as exc:
            self._propagate_rejection(command_name, exc)
            raise

    def is_fast_command_allowed(self, command_name: str, requires_control: bool = True) -> bool:
        """Check whether a fast command is allowed by the current controlMode.

        :param command_name: Name of the Tango command to check.
        :param requires_control: True if the command needs MONITOR_AND_CONTROL. False if it
            only needs monitoring (MONITOR_NO_CONTROL or MONITOR_AND_CONTROL).

        :raises StateModelError: If the controlMode does not allow the command.

        :return: True if the command is allowed.
        """
        if command_name == "SetStowMode":
            return True

        try:
            self._check_control_mode(requires_control)
            return True
        except faults.StateModelError as exc:
            self._propagate_rejection(command_name, exc)
            raise

    def check_attribute_write_allowed(self, attribute_name: str, requires_control: bool) -> None:
        """Check whether an attribute write is allowed by the current controlMode.

        :param attribute_name: Name of the Tango attribute being written.
        :param requires_control: True if the write needs MONITOR_AND_CONTROL. False if it
            only needs monitoring (MONITOR_NO_CONTROL or MONITOR_AND_CONTROL).

        :raises StateModelError: If the controlMode does not allow the write.
        """
        try:
            self._check_control_mode(requires_control)
        except faults.StateModelError as exc:
            self.logger.warning("Write to %s is not allowed: %s", attribute_name, exc)
            raise

    def _check_control_mode(self, requires_control: bool) -> None:
        """Raise if the current controlMode does not allow the requested access.

        :param requires_control: True if MONITOR_AND_CONTROL is needed. False if
            monitoring is enough.

        :raises StateModelError: If the controlMode does not allow it.
        """
        if requires_control:
            self.check_component_controlled()
        elif self._control_mode == ControlMode.NO_MONITOR_NO_CONTROL:
            control_mode = ControlMode(self._control_mode).name
            raise faults.StateModelError(f"Monitoring is disabled: controlMode is {control_mode}")

    def _propagate_rejection(self, command_name: str, exc: Exception) -> None:
        """Record and log a rejected command.

        :param command_name: Name of the rejected Tango command.
        :param exc: The reason the command was rejected.
        """
        failure = (str(time.time()), command_name, str(exc))  # time, command, reason
        self._record_last_command_failure(failure)
        self.logger.warning("Command %s is not allowed: %s", command_name, exc)

    def _clear_scan_id(self):
        # TODO use attribute from signal approach
        self._scan_id = ""
        self.push_change_event("scanID", self._scan_id)
        self.push_archive_event("scanID", self._scan_id)

    def _invalidate_ap_manager_linked_attrs(self) -> None:
        """Invalidate attributes that are not applicable when AP Manager is monitored."""
        ds_sub_cm = self.component_manager.sub_component_managers["DS"]
        if isinstance(ds_sub_cm, APComponentManager):
            invaliation_time = time.time()
            # The dict key is the attr to invalidate, with the value being the
            # attr value to be assigned to the invalid attribute
            attrs_to_invalidate = {
                "trackTableCurrentIndex": 0,
                "trackTableEndIndex": 0,
            }

            for attr_name, attr_value in attrs_to_invalidate.items():
                attr_obj = getattr(self, attr_name)
                attr_obj.set_value_date_quality(
                    attr_value,
                    invaliation_time,
                    AttrQuality.ATTR_INVALID,
                )

    def _configure_additional_user_tags_for_logging(self):
        """Append user tags to log records."""

        class UserTagsFilter(logging.Filter):
            """Filter to add user tags to log records."""

            def filter(self, record: logging.LogRecord) -> bool:
                user_type = getattr(record, "user", "")
                if user_type:
                    record.tags += f",user:{user_type}"  # ty: ignore[unresolved-attribute]

                return True

        self.logger.addFilter(UserTagsFilter())

    @override
    def create_component_manager(self) -> DishManagerComponentManager:
        """Create the component manager for DishManager.

        :return: Instance of DishManagerComponentManager
        :rtype: DishManagerComponentManager
        """
        self._configure_additional_user_tags_for_logging()

        # Set the DSDeviceFqdn to the DEFAULT_DS_MANAGER_TRL if both the AP
        # Manager TRL and DS Manager TRL properties are not configured
        ds_device_fqdn = self.DSDeviceFqdn
        if not self.APManagerDeviceFqdn and not ds_device_fqdn:
            ds_device_fqdn = DEFAULT_DS_MANAGER_TRL

        return DishManagerComponentManager(
            self.logger,
            self._update_version_of_subdevice_on_success,
            self._attr_quality_state_changed,
            self.get_name(),
            ds_device_fqdn,
            self.APManagerDeviceFqdn,
            self.SPFDeviceFqdn,
            self.SPFRxDeviceFqdn,
            self.B5DCDeviceFqdn,
            self.DefaultActionTimeoutSeconds,
            communication_state_callback=self._communication_state_changed,
            component_state_callback=self._component_state_changed,
            wms_device_names=self.WMSDeviceNames,
            default_watchdog_timeout=self.DefaultWatchdogTimeout,
            default_mean_wind_speed_threshold=self.MeanWindSpeedThreshold,
            default_wind_gust_threshold=self.WindGustThreshold,
            wind_stow_callback=self._wind_stow_inform,
            check_component_controlled=self.check_component_controlled,
            clear_scan_id_callback=self._clear_scan_id,
            record_command_callback=self._record_command,
            last_tango_event_error_callback=self._update_last_tango_event_error,
            last_command_failure_callback=self._record_last_command_failure,
            abort_lrc_callback=self.execute_Abort,
            health_report_callback=self._report_health_from_component_manager,
        )

    # ---------
    # Callbacks
    # ---------

    def _update_status(self, status: str, user_operator=True) -> None:
        """Update the status of the device."""
        self.set_status(status)
        if user_operator:
            self.logger.info(status, extra=OPERATOR_TAG)
        else:
            self.logger.debug(status)

    def _update_version_of_subdevice_on_success(self, device: DishDevice, build_state: str):
        """Update the version information of subdevice if connection is successful."""
        try:
            self._build_state = self._release_info.update_build_state(device, build_state)
            self.logger.info(
                "Updated build state information for %s device: %s.",
                device.value,
                build_state,
                extra=OPERATOR_TAG,
            )
        except AttributeError:
            self.logger.warning(
                "Failed to update build state information for %s device.",
                device.value,
                extra=OPERATOR_TAG,
            )

    def _attr_quality_state_changed(
        self, attribute_name: str, new_attribute_quality: AttrQuality
    ) -> None:
        attr_name = self._component_state_attr_map.get(attribute_name)
        attr_value = self.component_manager.component_state.get(attribute_name)
        if attr_name:
            attribute_object = getattr(self, attr_name, None)
            if attribute_object:
                if attribute_object.get_quality() != new_attribute_quality:
                    attribute_object.set_value(attr_value)
                    attribute_object.set_quality(new_attribute_quality, True)

    def _report_health_from_component_manager(
        self, health_state: HealthState, health_info: list[str]
    ) -> None:
        """Report the health computed by the component manager.

        healthState and healthInfo are signals that can only be updated through
        report_health(). While controlMode is NO_MONITOR_NO_CONTROL the base class marks
        the health as unknown and report_health() raises, so late sub-device updates
        (e.g. while communication is being stopped) are dropped.

        :param health_state: the dish health state
        :param health_info: the reasons for the health state
        """
        if self.is_component_marked_unknown():
            self.logger.debug(
                "Health is marked unknown, not reporting %s %s", health_state, health_info
            )
            return
        self.report_health(health_state, health_info)

    def _communication_state_changed(self, communication_state: CommunicationStatus) -> None:
        if self.component_manager.wind_stow_active:
            return

        # gets its turn when wind condition is normal
        # NOTE remove dev state update if migration to use <x>EmitMixin happens
        if communication_state == CommunicationStatus.NOT_ESTABLISHED:
            states = self.component_manager.get_sub_device_communication_states()
            lost = sorted(
                name
                for name, state in states.items()
                if state == CommunicationStatus.NOT_ESTABLISHED
            )
            message = f"Connection lost to: {', '.join(lost)}"
            # healthState and healthInfo are reported by the component manager, which
            # recomputes them from the sub-device states right after this callback
            self.set_state(DevState.ALARM)
            self.set_status(message)
        elif communication_state == CommunicationStatus.ESTABLISHED:
            self.set_state(DevState.ON)
            self.set_status("Connection to all sub-devices is established")
        elif communication_state == CommunicationStatus.DISABLED:
            # health update is handled in write_ControlMode == NO_MONITOR_NO_CONTROL
            self.set_state(DevState.DISABLE)
            self.set_status("Connection to sub-devices is disabled")

    def _component_state_changed(self, **component_state):
        def change_case(attr_name):
            """Convert camel case string to snake case.

            The snake case output is prefixed by an underscore to
            match the naming convention of the attribute variables.

            Example:
            dishMode > _dish_mode
            capture > _capture
            b3CapabilityState > _b3_capability_state

            Source: https://www.geeksforgeeks.org/
            python-program-to-convert-camel-case-string-to-snake-case/

            """
            # pylint: disable=line-too-long
            return (
                f"_{reduce(lambda x, y: x + ('_' if y.isupper() else '') + y, attr_name).lower()}"  # noqa: E501
            )

        # The component manager pushes outside its state lock, so two threads can
        # call this for the same key and the older value could be published last.
        # Hold the device monitor for the whole push and read the value inside it:
        # pushes are then serialised, and the last one always carries the newest
        # state. The monitor is re-entrant, so command threads that already hold
        # it (e.g. attribute writes) are not blocked.
        component_manager = getattr(self, "component_manager", None)
        with AutoTangoMonitor(self):
            for comp_state_name, passed_value in component_state.items():
                comp_state_value = (
                    component_manager.component_state.get(comp_state_name, passed_value)
                    if component_manager is not None
                    else passed_value
                )
                attribute_name = self._component_state_attr_map.get(
                    comp_state_name, comp_state_name
                )
                attribute_variable = change_case(attribute_name)
                setattr(self, attribute_variable, comp_state_value)
                self.push_change_event(attribute_name, comp_state_value)
                self.push_archive_event(attribute_name, comp_state_value)
                self.push_alarm_event(attribute_name, comp_state_value)

    def _wind_stow_inform(self, **computed_averages):
        """Updates the device state and status based on wind condition.

        If the dish is stowed due to high wind and the alarm has not been cleared,
        the device enters ALARM state with a message showing the wind data.

        If the dish is stowed but conditions have normalized (alarm reset allowed),
        the device returns to ON state and the stow flag is cleared.
        """
        wind_stow_active = self.component_manager.wind_stow_active
        reset_alarm = self.component_manager.reset_alarm

        if wind_stow_active and not reset_alarm:
            alarm_status_msg = f"Dish stowed due to extreme wind condition: {computed_averages}."
            self.set_state(DevState.ALARM)
            self.set_status(alarm_status_msg)
        elif wind_stow_active and reset_alarm:
            self.set_state(DevState.ON)
            # ensure this runs only once after the conditions return to normal
            self.component_manager.wind_stow_active = False

    # ----------
    # Attributes
    # ----------

    # pylint: disable=invalid-name
    lastCommandedMode = attribute_from_signal(  # noqa: N815
        _last_commanded_mode,
        dtype=(str,),
        max_dim_x=2,
        access=AttrWriteType.READ,
        doc=(
            "Reports when and which was the last commanded mode change (not when completed). "
            "Time is a UNIX UTC timestamp."
        ),
    )

    lastCommandInvoked = attribute_from_signal(  # noqa: N815
        _last_command_invoked,
        dtype=(str,),
        max_dim_x=2,
        access=AttrWriteType.READ,
        doc="Stores the name and timestamp (in UNIX UTC format) of the last invoked command.",
    )

    lastCommandFailure = attribute_from_signal(  # noqa: N815
        _last_command_failure,
        dtype=(str,),
        max_dim_x=3,
        access=AttrWriteType.READ,
        doc="Stores the timestamp, command name, and reason for the last command failure.",
    )

    lastTangoEventError = attribute_from_signal(  # noqa: N815
        _last_tango_event_error,
        dtype=(str, str, str, str),
        max_dim_x=4,
        access=AttrWriteType.READ,
        doc=(
            "Reports the last tango error event received from a subservient device. "
            "The returned tuple contains:"
            "- Timestamp of the error (UNIX UTC format)"
            "- Device name (TRL of the device which emitted the error event)"
            "- Attribute name (the attribute subscription the error was reported on)"
            "- Reason for the error (as reported by tango)"
        ),
    )

    lastCommandedPointingParams = attribute_from_signal(  # noqa: N815
        _last_commanded_pointing_params,
        dtype=str,
        access=AttrWriteType.READ,
        doc=(
            "Default empty string when not set, and is a JSON string "
            "of the last requested global pointing model when set."
        ),
    )

    @attribute(
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Displays connection status to SPF device",
    )
    def spfConnectionState(self):
        """Returns the spf connection state."""
        return self.component_manager.component_state.get(
            "spfconnectionstate", CommunicationStatus.NOT_ESTABLISHED
        )

    @attribute(
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Displays connection status to SPFRx device",
    )
    def spfrxConnectionState(self):
        """Returns the spfrx connection state."""
        return self.component_manager.component_state.get(
            "spfrxconnectionstate", CommunicationStatus.NOT_ESTABLISHED
        )

    @attribute(
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Displays connection status to DS device",
    )
    def dsConnectionState(self):
        """Returns the ds connection state."""
        return self.component_manager.component_state.get(
            "dsconnectionstate", CommunicationStatus.NOT_ESTABLISHED
        )

    @attribute(
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Displays connection status to wms device",
    )
    def wmsConnectionState(self):
        """Returns the wms connection state."""
        return self.component_manager.component_state.get(
            "wmsconnectionstate", CommunicationStatus.NOT_ESTABLISHED
        )

    @attribute(
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Return the status of the connection to the B5DC proxy.",
    )
    def b5dcConnectionState(self) -> CommunicationStatus:
        """Return the status of the connection to the B5DC proxy."""
        return self.component_manager.component_state.get(
            "b5dcconnectionstate", CommunicationStatus.NOT_ESTABLISHED
        )

    @attribute(
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Return the status of the connection of the DSManager device to the dish controller.",
    )
    def dscConnectionState(self) -> CommunicationStatus:
        """Return the status of the connection of the DSManager device to the dish controller."""
        return self.component_manager.component_state.get(
            "dscconnectionstate", CommunicationStatus.NOT_ESTABLISHED
        )

    @attribute(
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Return the status of the connection of the B5dc Proxy device to the B5dc server.",
    )
    def b5dcServerConnectionState(self) -> CommunicationStatus:
        """Return the status of the connection of the B5dc Proxy device to the B5dc server."""
        return self.component_manager.component_state.get(
            "b5dcserverconnectionstate", CommunicationStatus.NOT_ESTABLISHED
        )

    @attribute(
        max_dim_x=3,
        dtype=(float,),
        doc="[0] Timestamp\n[1] Azimuth\n[2] Elevation",
        access=AttrWriteType.READ,
    )
    def achievedPointing(self):
        """Returns the current achieved pointing for both axis."""
        return self.component_manager.component_state.get("achievedpointing", [0.0, 0.0, 0.0])

    @attribute(
        dtype=bool,
        doc="Indicates whether the Dish is on target or not based on the "
        "pointing error and time period parameters defined in "
        "configureTargetLock.",
        access=AttrWriteType.READ,
    )
    def achievedTargetLock(self):
        """Returns the achievedTargetLock."""
        return self.component_manager.component_state.get("achievedtargetlock", False)

    @attribute(
        dtype=DscCmdAuthType,
        doc="Indicates who has command authority",
        access=AttrWriteType.READ,
    )
    def dscCmdAuth(self) -> DscCmdAuthType:
        """Returns the DSC command authority."""
        return self.component_manager.component_state.get("dsccmdauth", None)

    @attribute(
        dtype=int,
        doc="Actual used index in the track table",
        access=AttrWriteType.READ,
    )
    def trackTableCurrentIndex(self) -> int:
        """Index of current point being tracked in the track table."""
        return self.component_manager.component_state.get("tracktablecurrentindex", None)

    @attribute(
        dtype=int,
        doc="End index in the track table",
        access=AttrWriteType.READ,
    )
    def trackTableEndIndex(self) -> int:
        """Index of last point in the track table."""
        return self.component_manager.component_state.get("tracktableendindex", None)

    @attribute(
        dtype=float,
        doc="""The current attenuation value for attenuator 1 on the
        H/X polarization.""",
        access=AttrWriteType.READ_WRITE,
    )
    def attenuation1PolHX(self):
        """Get the attenuation Pol H/X for attenuator 1."""
        return self.component_manager.component_state.get("attenuation1polhx", 0.0)

    @attenuation1PolHX.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def attenuation1PolHX(self, value):
        """Set the attenuation Pol H/X for attenuator 1."""
        spfrx_com_man = self.component_manager.sub_component_managers["SPFRX"]
        spfrx_com_man.write_attribute_value("attenuation1PolHX", value)

    @attribute(
        dtype=float,
        doc="""The current attenuation value for attenuator 1 on the
        V/Y polarization.""",
        access=AttrWriteType.READ_WRITE,
    )
    def attenuation1PolVY(self):
        """Get the attenuation Pol V/Y for attenuator 1."""
        return self.component_manager.component_state.get("attenuation1polvy", 0.0)

    @attenuation1PolVY.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def attenuation1PolVY(self, value):
        """Set the attenuation Pol V/Y for attenuator 1."""
        spfrx_com_man = self.component_manager.sub_component_managers["SPFRX"]
        spfrx_com_man.write_attribute_value("attenuation1PolVY", value)

    @attribute(
        dtype=float,
        doc="""The current attenuation value for attenuator 2 on the
        H/X polarization.""",
        access=AttrWriteType.READ_WRITE,
    )
    def attenuation2PolHX(self):
        """Get the attenuation Pol H/X for attenuator 2."""
        return self.component_manager.component_state.get("attenuation2polhx", 0.0)

    @attenuation2PolHX.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def attenuation2PolHX(self, value):
        """Set the attenuation Pol H/X for attenuator 2."""
        spfrx_com_man = self.component_manager.sub_component_managers["SPFRX"]
        spfrx_com_man.write_attribute_value("attenuation2PolHX", value)

    @attribute(
        dtype=float,
        doc="""The current attenuation value for attenuator 2 on the
        V/Y polarization.""",
        access=AttrWriteType.READ_WRITE,
    )
    def attenuation2PolVY(self):
        """Get the attenuation Pol H/X for attenuator 2."""
        return self.component_manager.component_state.get("attenuation2polvy", 0.0)

    @attenuation2PolVY.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def attenuation2PolVY(self, value):
        """Set the attenuation Pol V/Y for attenuator 2."""
        spfrx_com_man = self.component_manager.sub_component_managers["SPFRX"]
        spfrx_com_man.write_attribute_value("attenuation2PolVY", value)

    @attribute(
        dtype=float,
        doc="""The current total attenuation value across both attenuators on the
        H/X polarization.""",
        access=AttrWriteType.READ_WRITE,
    )
    def attenuationPolHX(self):
        """Get the total attenuation Pol H/X."""
        return self.component_manager.component_state.get("attenuationpolhx", 0.0)

    @attenuationPolHX.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def attenuationPolHX(self, value):
        """Set the total attenuation Pol H/X."""
        spfrx_com_man = self.component_manager.sub_component_managers["SPFRX"]
        spfrx_com_man.write_attribute_value("attenuationPolHX", value)

    @attribute(
        dtype=float,
        doc="""The current total attenuation value across both attenuators on the
        V/Y polarization.""",
        access=AttrWriteType.READ_WRITE,
    )
    def attenuationPolVY(self):
        """Get the total attenuation Pol V/Y."""
        return self.component_manager.component_state.get("attenuationpolvy", 0.0)

    @attenuationPolVY.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def attenuationPolVY(self, value):
        """Set the total attenuation Pol V/Y."""
        spfrx_com_man = self.component_manager.sub_component_managers["SPFRX"]
        spfrx_com_man.write_attribute_value("attenuationPolVY", value)

    @attribute(
        dtype=int,
        access=AttrWriteType.READ,
        doc="Returns the kValue for SPFRX",
    )
    def kValue(self):
        """Returns the kValue for SPFRX."""
        return self.component_manager.component_state["kvalue"]

    @attribute(
        dtype=bool,
        doc="Indicates that the Dish has moved beyond an azimuth wrap limit.",
    )
    def azimuthOverWrap(self):
        """Returns the azimuthOverWrap."""
        return self._azimuth_over_wrap

    @attribute(
        dtype=float,
        doc="Actual cross-elevation static offset (arcsec)",
        access=AttrWriteType.READ,
    )
    def actStaticOffsetValueXel(self) -> float:
        """Indicate actual cross-elevation static offset in arcsec."""
        return self.component_manager.component_state.get("actstaticoffsetvaluexel", 0.0)

    @attribute(
        dtype=float,
        doc="Actual elevation static offset (arcsec)",
        access=AttrWriteType.READ,
    )
    def actStaticOffsetValueEl(self) -> float:
        """Indicate actual elevation static offset in arcsec."""
        return self.component_manager.component_state.get("actstaticoffsetvalueel", 0.0)

    @attribute(
        dtype=(float,),
        max_dim_x=BAND_POINTING_MODEL_PARAMS_LENGTH,
        doc="""
            Parameters for (local) Band 0 pointing models used by Dish to do pointing corrections.

            When writing to this attribute, the selected band for correction will be set to B0.

            Band pointing model parameters are:
            [0] IA, [1] CA, [2] NPAE, [3] AN, [4] AN0, [5] AW, [6] AW0, [7] ACEC, [8] ACES,
            [9] ABA, [10] ABphi, [11] IE, [12] ECEC, [13] ECES, [14] HECE4,
            [15] HESE4, [16] HECE8, [17] HESE8
        """,
        access=AttrWriteType.READ_WRITE,
    )
    def band0PointingModelParams(self):
        """Returns the band0PointingModelParams."""
        return self.component_manager.component_state.get("band0pointingmodelparams", [])

    @band0PointingModelParams.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band0PointingModelParams(self, value):
        """Set the band0PointingModelParams."""
        self.component_manager.update_pointing_model_params("band0PointingModelParams", value)

    @attribute(
        dtype=(float,),
        max_dim_x=BAND_POINTING_MODEL_PARAMS_LENGTH,
        doc="""
            Parameters for (local) Band 1 pointing models used by Dish to do pointing corrections.

            When writing to this attribute, the selected band for correction will be set to B1.

            Band pointing model parameters are:
            [0] IA, [1] CA, [2] NPAE, [3] AN, [4] AN0, [5] AW, [6] AW0, [7] ACEC, [8] ACES,
            [9] ABA, [10] ABphi, [11] IE, [12] ECEC, [13] ECES, [14] HECE4,
            [15] HESE4, [16] HECE8, [17] HESE8
        """,
        access=AttrWriteType.READ_WRITE,
    )
    def band1PointingModelParams(self):
        """Returns the band1PointingModelParams."""
        return self.component_manager.component_state.get("band1pointingmodelparams", [])

    @band1PointingModelParams.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band1PointingModelParams(self, value):
        """Set the band1PointingModelParams."""
        self.component_manager.update_pointing_model_params("band1PointingModelParams", value)

    @attribute(
        dtype=(float,),
        max_dim_x=BAND_POINTING_MODEL_PARAMS_LENGTH,
        doc="""
            Parameters for (local) Band 2 pointing models used by Dish to do pointing corrections.

            When writing to this attribute, the selected band for correction will be set to B2.

            Band pointing model parameters are:
            [0] IA, [1] CA, [2] NPAE, [3] AN, [4] AN0, [5] AW, [6] AW0, [7] ACEC, [8] ACES,
            [9] ABA, [10] ABphi, [11] IE, [12] ECEC, [13] ECES, [14] HECE4,
            [15] HESE4, [16] HECE8, [17] HESE8
        """,
        access=AttrWriteType.READ_WRITE,
    )
    def band2PointingModelParams(self):
        """Returns the band2PointingModelParams."""
        return self.component_manager.component_state.get("band2pointingmodelparams", [])

    @band2PointingModelParams.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band2PointingModelParams(self, value):
        """Set the band2PointingModelParams."""
        self.component_manager.update_pointing_model_params("band2PointingModelParams", value)

    @attribute(
        dtype=(float,),
        max_dim_x=BAND_POINTING_MODEL_PARAMS_LENGTH,
        doc="""
            Parameters for (local) Band 3 pointing models used by Dish to do pointing corrections.

            When writing to this attribute, the selected band for correction will be set to B3.

            Band pointing model parameters are:
            [0] IA, [1] CA, [2] NPAE, [3] AN, [4] AN0, [5] AW, [6] AW0, [7] ACEC, [8] ACES,
            [9] ABA, [10] ABphi, [11] IE, [12] ECEC, [13] ECES, [14] HECE4,
            [15] HESE4, [16] HECE8, [17] HESE8
        """,
        access=AttrWriteType.READ_WRITE,
    )
    def band3PointingModelParams(self):
        """Returns the band3PointingModelParams."""
        return self.component_manager.component_state.get("band3pointingmodelparams", [])

    @band3PointingModelParams.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band3PointingModelParams(self, value):
        """Set the band3PointingModelParams."""
        self.component_manager.update_pointing_model_params("band3PointingModelParams", value)

    @attribute(
        dtype=(float,),
        max_dim_x=BAND_POINTING_MODEL_PARAMS_LENGTH,
        doc="""
            Parameters for (local) Band 4 pointing models used by Dish to do pointing corrections.

            When writing to this attribute, the selected band for correction will be set to B4.

            Band pointing model parameters are:
            [0] IA, [1] CA, [2] NPAE, [3] AN, [4] AN0, [5] AW, [6] AW0, [7] ACEC, [8] ACES,
            [9] ABA, [10] ABphi, [11] IE, [12] ECEC, [13] ECES, [14] HECE4,
            [15] HESE4, [16] HECE8, [17] HESE8
        """,
        access=AttrWriteType.READ_WRITE,
    )
    def band4PointingModelParams(self):
        """Returns the band4PointingModelParams."""
        return self.component_manager.component_state.get("band4pointingmodelparams", [])

    @band4PointingModelParams.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band4PointingModelParams(self, value):
        """Set the band4PointingModelParams."""
        self.component_manager.update_pointing_model_params("band4PointingModelParams", value)

    @attribute(
        dtype=(float,),
        max_dim_x=18,
        access=AttrWriteType.READ_WRITE,
        doc="Parameters for (local) Band 5a pointing models used by Dish to "
        "do pointing corrections.",
    )
    def band5aPointingModelParams(self):
        """Returns the band5aPointingModelParams."""
        return self._band5a_pointing_model_params

    @band5aPointingModelParams.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band5aPointingModelParams(self, value):
        """Set the band5aPointingModelParams."""
        self.component_manager.update_pointing_model_params("band5aPointingModelParams", value)

    @attribute(
        dtype=(float,),
        max_dim_x=18,
        access=AttrWriteType.READ_WRITE,
        doc="Parameters for (local) Band 5b pointing models used by Dish to "
        "do pointing corrections.",
    )
    def band5bPointingModelParams(self):
        """Returns the band5bPointingModelParams."""
        return self._band5b_pointing_model_params

    @band5bPointingModelParams.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band5bPointingModelParams(self, value):
        """Set the band5bPointingModelParams."""
        self.component_manager.update_pointing_model_params("band5bPointingModelParams", value)

    @attribute(
        dtype=float,
        access=AttrWriteType.WRITE,
        doc="BAND1 absolute sampler clock frequency (base plus offset).",
    )
    def band1SamplerFrequency(self):
        """Returns the band1SamplerFrequency."""
        return self._band1_sampler_frequency

    @band1SamplerFrequency.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band1SamplerFrequency(self, value):
        """Set the band1SamplerFrequency."""
        # pylint: disable=attribute-defined-outside-init
        self._band1_sampler_frequency = value
        self.push_change_event("band1SamplerFrequency", value)
        self.push_archive_event("band1SamplerFrequency", value)

    @attribute(
        dtype=float,
        access=AttrWriteType.WRITE,
        doc="BAND2 absolute sampler clock frequency (base plus offset).",
    )
    def band2SamplerFrequency(self):
        """Returns the band2SamplerFrequency."""
        return self._band2_sampler_frequency

    @band2SamplerFrequency.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band2SamplerFrequency(self, value):
        """Set the band2SamplerFrequency."""
        # pylint: disable=attribute-defined-outside-init
        self._band2_sampler_frequency = value
        self.push_change_event("band2SamplerFrequency", value)
        self.push_archive_event("band2SamplerFrequency", value)

    @attribute(
        dtype=float,
        access=AttrWriteType.WRITE,
        doc="BAND3 absolute sampler clock frequency (base plus offset).",
    )
    def band3SamplerFrequency(self):
        """Returns the band3SamplerFrequency."""
        return self._band3_sampler_frequency

    @band3SamplerFrequency.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band3SamplerFrequency(self, value):
        """Set the band3SamplerFrequency."""
        # pylint: disable=attribute-defined-outside-init
        self._band3_sampler_frequency = value
        self.push_change_event("band3SamplerFrequency", value)
        self.push_archive_event("band3SamplerFrequency", value)

    @attribute(
        dtype=float,
        access=AttrWriteType.WRITE,
        doc="BAND4 absolute sampler clock frequency (base plus offset).",
    )
    def band4SamplerFrequency(self):
        """Returns the band4SamplerFrequency."""
        return self._band4_sampler_frequency

    @band4SamplerFrequency.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band4SamplerFrequency(self, value):
        """Set the band4SamplerFrequency."""
        # pylint: disable=attribute-defined-outside-init
        self._band4_sampler_frequency = value
        self.push_change_event("band4SamplerFrequency", value)
        self.push_archive_event("band4SamplerFrequency", value)

    @attribute(
        dtype=float,
        access=AttrWriteType.WRITE,
        doc="BAND5a absolute sampler clock frequency (base plus offset).",
    )
    def band5aSamplerFrequency(self):
        """Returns the band5aSamplerFrequency."""
        return self._band5a_sampler_frequency

    @band5aSamplerFrequency.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band5aSamplerFrequency(self, value):
        """Set the band5aSamplerFrequency."""
        # pylint: disable=attribute-defined-outside-init
        self._band5a_sampler_frequency = value
        self.push_change_event("band5aSamplerFrequency", value)
        self.push_archive_event("band5aSamplerFrequency", value)

    @attribute(
        dtype=float,
        access=AttrWriteType.WRITE,
        doc="BAND5b absolute sampler clock frequency (base plus offset).",
    )
    def band5bSamplerFrequency(self):
        """Returns the band5bSamplerFrequency."""
        return self._band5b_sampler_frequency

    @band5bSamplerFrequency.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def band5bSamplerFrequency(self, value):
        """Set the band5bSamplerFrequency."""
        # pylint: disable=attribute-defined-outside-init
        self._band5b_sampler_frequency = value
        self.push_change_event("band5bSamplerFrequency", value)
        self.push_archive_event("band5bSamplerFrequency", value)

    @attribute(
        dtype=bool,
        doc="Indicates whether Dish is capturing data in the configured band or not.",
    )
    def capturing(self):
        """Returns the capturing."""
        return self.component_manager.component_state.get("capturing", False)

    @attribute(
        dtype=Band,
        doc="The frequency band that the Dish is configured to capture data in.",
    )
    def configuredBand(self):
        """Returns the configuredBand."""
        return self.component_manager.component_state.get("configuredband", Band.UNKNOWN)

    @attribute(
        dtype=(float,),
        max_dim_x=2,
        access=AttrWriteType.WRITE,
        doc="[0] Pointing error\n[1] Time period",
    )
    def configureTargetLock(self):
        """Returns the configureTargetLock."""
        return self._configure_target_lock

    @configureTargetLock.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def configureTargetLock(self, value):
        """Set the configureTargetLock."""
        # pylint: disable=attribute-defined-outside-init
        self._configure_target_lock = value
        ds_com_man = self.component_manager.sub_component_managers["DS"]
        ds_com_man.write_attribute_value("configureTargetLock", value)

    @attribute(
        max_dim_x=2,
        dtype=(float,),
        access=AttrWriteType.READ,
        doc="Azimuth axis desired pointing as reported by the dish structure controller's"
        " Tracking.TrackStatus.p_desired_Az field.",
    )
    def desiredPointingAz(self) -> list[float]:
        """Returns the azimuth desiredPointing."""
        return self.component_manager.component_state.get("desiredpointingaz", [0.0, 0.0])

    @attribute(
        max_dim_x=2,
        dtype=(float,),
        access=AttrWriteType.READ,
        doc="Elevation axis desired pointing as reported by the dish structure controller's"
        " Tracking.TrackStatus.p_desired_El field.",
    )
    def desiredPointingEl(self) -> list[float]:
        """Returns the elevation desiredPointing."""
        return self.component_manager.component_state.get("desiredpointingel", [0.0, 0.0])

    @attribute(
        dtype=DishMode,
        doc="Dish rolled-up operating mode in Dish Control Model (SCM) notation",
    )
    def dishMode(self):
        """Returns the dishMode."""
        return self.component_manager.component_state.get("dishmode", DishMode.UNKNOWN)

    @attribute(
        dtype=float,
        access=AttrWriteType.WRITE,
        doc="Configures the Max Short Term Average Power (5sec‐10min) in "
        "kilowatt that the DSH instance is curtailed to while "
        "dshPowerCurtailment is [TRUE]. The default value is 13.5.",
    )
    def dshMaxShortTermPower(self):
        """Returns the dshMaxShortTermPower."""
        return self._dsh_max_short_term_power

    @dshMaxShortTermPower.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def dshMaxShortTermPower(self, value):
        """Set the dshMaxShortTermPower."""
        # pylint: disable=attribute-defined-outside-init
        self._dsh_max_short_term_power = value
        self.push_change_event("dshMaxShortTermPower", value)
        self.push_archive_event("dshMaxShortTermPower", value)

    @attribute(
        dtype=bool,
        access=AttrWriteType.READ_WRITE,
        doc="The Max Short Term Average Power (5sec‐10min) of each DSH "
        "instance is curtailed to the value configured in "
        "dshMaxShortTermPower. The default condition is [TRUE] ‐ "
        "power curtailment is on. With power curtailment [TRUE], all DSH "
        "functionality is available but at reduced performance (for example "
        "reduced slew rates). With power curtailment [FALSE], all DSH "
        "functionality is available at full performance (for example "
        "maximum slew rates).",
    )
    def dshPowerCurtailment(self):
        """Returns the dshPowerCurtailment."""
        return self._dsh_power_curtailment

    @dshPowerCurtailment.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def dshPowerCurtailment(self, value):
        """Set the dshPowerCurtailment."""
        # pylint: disable=attribute-defined-outside-init
        self._dsh_power_curtailment = value
        self.push_change_event("dshPowerCurtailment", value)
        self.push_archive_event("dshPowerCurtailment", value)

    @attribute(
        dtype=(float,),
        max_dim_x=8202,
        access=AttrWriteType.READ,
        doc="Note: This attribute maps to the spectrum sample attribute from the SPFRx"
        "Report the SPFRX spectrum sample data "
        "Spectrum sample data from the spectrometer as a packed DevFloat array. "
        "The array contains a UTC timestamp followed by multiple spectral datasets. "
        "Index layout: "
        "[0-1]: UTC timestamp in seconds, "
        "[2-1026]: P_on,X (1025 floats), "
        "[1027-2051]: P_on,Y (1025 floats), "
        "[2052-3076]: P_on,XY real (1025 floats), "
        "[3077-4101]: P_on,XY imaginary (1025 floats), "
        "[4102-5126]: P_off,X (1025 floats), "
        "[5127-6151]: P_off,Y (1025 floats), "
        "[6152-7176]: P_off,XY real (1025 floats), "
        "[7177-8201]: P_off,XY imaginary (1025 floats). ",
    )
    def spectrumSample(self):
        """Returns the SPFRX spectrum sample data."""
        spfrx_com_man = self.component_manager.sub_component_managers["SPFRX"]
        return spfrx_com_man.read_attribute_value("spectrumsample", log_read=False)

    @attribute(dtype=(float,), access=AttrWriteType.WRITE)
    def noiseDiodeConfig(self):
        """Returns the noiseDiodeConfig."""
        return self._noise_diode_config

    @noiseDiodeConfig.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def noiseDiodeConfig(self, value):
        """Set the noiseDiodeConfig."""
        # pylint: disable=attribute-defined-outside-init
        self._noise_diode_config = value
        self.push_change_event("noiseDiodeConfig", value)
        self.push_archive_event("noiseDiodeConfig", value)

    @attribute(dtype=PointingState)
    def pointingState(self):
        """Returns the pointingState."""
        return self.component_manager.component_state.get("pointingstate", PointingState.UNKNOWN)

    @attribute(
        dtype=(float,),
        max_dim_x=3000,
        access=AttrWriteType.READ_WRITE,
        doc="Timestamp of i-th coordinate in table (max 1000 coordinates) given "
        "in milliseconds since TAI epoch, representing time at which "
        "Dish should track i-th coordinate.\n Azimuth of i-th coordinate in "
        "table (max 1000 points) given in degrees.\n Elevation of i-th "
        "coordinate in table (max points coordinates) given in degrees",
    )
    def programTrackTable(self):
        """Returns the programTrackTable."""
        return self._program_track_table

    @programTrackTable.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def programTrackTable(self, table):
        """Set the programTrackTable."""
        # pylint: disable=attribute-defined-outside-init
        # Spectrum that is a multiple of 3 values:
        # - (timestamp, azimuth coordinate, elevation coordinate)
        # i.e. [tai_0, az_pos_0, el_pos_0, ..., tai_n, az_pos_n, el_pos_n]

        # perform input validation on table
        try:
            TrackLoadTableFormatting().check_track_table_input_valid(
                table,
                TRACK_LOAD_FUTURE_THRESHOLD_SEC,
            )
        except TrackTableTimestampError as te:
            self.logger.warning("Track table timestamp warning: %s", te, extra=OPERATOR_TAG)
        except ValueError as ve:
            raise ve

        length_of_table = len(table)
        sequence_length = length_of_table // 3

        result_code, msg = self.component_manager.track_load_table(
            sequence_length, table, self._track_table_load_mode
        )

        if result_code == ResultCode.FAILED:
            raise RuntimeError(f"Write to programTrackTable failed: {msg}")
        self._program_track_table = table
        self.push_change_event("programTrackTable", table)
        self.push_archive_event("programTrackTable", table)

    @attribute(
        dtype=int,
        doc="Number of desiredPointing write values that the buffer has space "
        "for.\nNote: desiredPointing write values are stored by Dish in a "
        "buffer for application at the time specified in each desiredPointing "
        "record.",
    )
    def pointingBufferSize(self):
        """Returns the pointingBufferSize."""
        return self._pointing_buffer_size

    @attribute(
        dtype=(float,),
        max_dim_x=9,
        access=AttrWriteType.WRITE,
        doc="[0] Timestamp\n[1] Azimuth\n[2] Elevation\n[3] Azimuth speed\n"
        "[4] Elevation speed\n[5] Azimuth acceleration\n"
        "[6] Elevation acceleration\n[7] Azimuth jerk\n[8] Elevation jerk",
    )
    def polyTrack(self):
        """Returns the polyTrack."""
        return self._poly_track

    @polyTrack.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def polyTrack(self, value):
        """Set the polyTrack."""
        # pylint: disable=attribute-defined-outside-init
        self._poly_track = value
        self.push_change_event("polyTrack", value)
        self.push_archive_event("polyTrack", value)

    @attribute(dtype=PowerState)
    def powerState(self):
        """Returns the powerState."""
        return self._power_state

    @attribute(
        dtype=TrackInterpolationMode,
        access=AttrWriteType.READ_WRITE,
        doc="Selects the type of interpolation to be used in program tracking.",
    )
    def trackInterpolationMode(self):
        """Returns the trackInterpolationMode."""
        return self._track_interpolation_mode

    @trackInterpolationMode.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def trackInterpolationMode(self, value):
        """Set the trackInterpolationMode."""
        self.component_manager.set_track_interpolation_mode(value)

    @attribute(
        dtype=TrackProgramMode,
        access=AttrWriteType.READ_WRITE,
        doc="Selects the track program source (table A, table B, polynomial "
        "stream) used in the ACU for tracking. Coordinates given in the "
        "programTrackTable attribute are loaded in ACU in the selected table.",
    )
    def trackProgramMode(self):
        """Returns the trackProgramMode."""
        return self._track_program_mode

    @trackProgramMode.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def trackProgramMode(self, value):
        """Set the trackProgramMode."""
        # pylint: disable=attribute-defined-outside-init
        self._track_program_mode = value
        self.push_change_event("trackProgramMode", value)
        self.push_archive_event("trackProgramMode", value)

    @attribute(
        dtype=TrackTableLoadMode,
        access=AttrWriteType.READ_WRITE,
        doc="Selects track table load mode.\nWith ADD selected, Dish will "
        "add the coordinate set given in programTrackTable attribute to the "
        "list of pointing coordinates already loaded in ACU.\nWith NEW "
        "selected, Dish will delete the list of pointing coordinates "
        "previously loaded in ACU when new coordinates are given in the "
        "programTrackTable attribute.",
    )
    def trackTableLoadMode(self):
        """Returns the trackTableLoadMode."""
        return self._track_table_load_mode

    @trackTableLoadMode.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def trackTableLoadMode(self, value):
        """Set the trackTableLoadMode."""
        # pylint: disable=attribute-defined-outside-init
        self._track_table_load_mode = value
        self.push_change_event("trackTableLoadMode", value)
        self.push_archive_event("trackTableLoadMode", value)

    @attribute(
        dtype=CapabilityStates,
        access=AttrWriteType.READ,
        doc="Report the device b1CapabilityState",
    )
    def b1CapabilityState(self):
        """Returns the b1CapabilityState."""
        return self.component_manager.component_state.get(
            "b1capabilitystate", CapabilityStates.UNKNOWN
        )

    @attribute(
        dtype=CapabilityStates,
        access=AttrWriteType.READ,
        doc="Report the device b2CapabilityState",
    )
    def b2CapabilityState(self):
        """Returns the b2CapabilityState."""
        return self.component_manager.component_state.get(
            "b2capabilitystate", CapabilityStates.UNKNOWN
        )

    @attribute(
        dtype=CapabilityStates,
        access=AttrWriteType.READ,
        doc="Report the device b3CapabilityState",
    )
    def b3CapabilityState(self):
        """Returns the b3CapabilityState."""
        return self.component_manager.component_state.get(
            "b3capabilitystate", CapabilityStates.UNKNOWN
        )

    @attribute(
        dtype=CapabilityStates,
        access=AttrWriteType.READ,
        doc="Report the device b4CapabilityState",
    )
    def b4CapabilityState(self):
        """Returns the b4CapabilityState."""
        return self.component_manager.component_state.get(
            "b4capabilitystate", CapabilityStates.UNKNOWN
        )

    @attribute(
        dtype=CapabilityStates,
        access=AttrWriteType.READ,
        doc="Report the device b5aCapabilityState",
    )
    def b5aCapabilityState(self):
        """Returns the b5aCapabilityState."""
        return self.component_manager.component_state.get(
            "b5acapabilitystate", CapabilityStates.UNKNOWN
        )

    @attribute(
        dtype=CapabilityStates,
        access=AttrWriteType.READ,
        doc="Report the device b5bCapabilityState",
    )
    def b5bCapabilityState(self):
        """Returns the b5bCapabilityState."""
        return self.component_manager.component_state.get(
            "b5bcapabilitystate", CapabilityStates.UNKNOWN
        )

    @attribute(
        dtype=str,
        access=AttrWriteType.READ_WRITE,
        doc="Report the scanID for Scan",
    )
    def scanID(self):
        """Returns the scanID."""
        return self._scan_id

    @scanID.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def scanID(self, value):
        """Sets the scanID."""
        self._scan_id = value
        self.push_change_event("scanID", self._scan_id)
        self.push_archive_event("scanID", self._scan_id)

    @attribute(
        dtype=ControlMode,
        access=AttrWriteType.READ_WRITE,
        doc=(
            "Control mode for the SPF subdevice. NO_MONITOR_NO_CONTROL disables "
            "monitoring and control, stops communication, and excludes SPF from "
            "state aggregation. MONITOR_AND_CONTROL enables monitoring and control. "
            "MONITOR_NO_CONTROL is not implemented."
        ),
        memorized=True,
    )
    def spfControlMode(self):
        """Return the SPF control mode."""
        return self.component_manager.component_state.get(
            "spfcontrolmode", ControlMode.MONITOR_AND_CONTROL
        )

    @spfControlMode.write
    @controlled_write(requires_control=False)
    @time_tango_write()
    @log_tango_attr_write()
    def spfControlMode(self, value: ControlMode):
        """Set the SPF control mode."""
        self.component_manager.set_spf_control_mode(ControlMode(value))

    @attribute(
        dtype=ControlMode,
        access=AttrWriteType.READ_WRITE,
        doc=(
            "Control mode for the SPFRx subdevice. NO_MONITOR_NO_CONTROL disables "
            "monitoring and control, stops communication, and excludes SPFRx from "
            "state aggregation. MONITOR_AND_CONTROL enables monitoring and control. "
            "MONITOR_NO_CONTROL is not implemented."
        ),
        memorized=True,
    )
    def spfrxControlMode(self):
        """Return the SPFRx control mode."""
        return self.component_manager.component_state.get(
            "spfrxcontrolmode", ControlMode.MONITOR_AND_CONTROL
        )

    @spfrxControlMode.write
    @controlled_write(requires_control=False)
    @time_tango_write()
    @log_tango_attr_write()
    def spfrxControlMode(self, value: ControlMode):
        """Set the SPFRx control mode."""
        self.component_manager.set_spfrx_control_mode(ControlMode(value))

    @attribute(
        dtype=ControlMode,
        access=AttrWriteType.READ_WRITE,
        doc=(
            "Control mode for the B5DC subdevice. NO_MONITOR_NO_CONTROL disables "
            "monitoring and control, stops communication, and excludes B5DC from "
            "state aggregation. MONITOR_AND_CONTROL enables monitoring and control. "
            "MONITOR_NO_CONTROL is not implemented."
        ),
        memorized=True,
    )
    def b5dcControlMode(self):
        """Return the B5DC control mode."""
        return self.component_manager.component_state.get(
            "b5dccontrolmode", ControlMode.MONITOR_AND_CONTROL
        )

    @b5dcControlMode.write
    @controlled_write(requires_control=False)
    @time_tango_write()
    @log_tango_attr_write()
    def b5dcControlMode(self, value: ControlMode):
        """Set the B5DC control mode."""
        self.component_manager.set_b5dc_control_mode(ControlMode(value))

    @attribute(
        dtype=NoiseDiodeMode,
        access=AttrWriteType.READ_WRITE,
        doc="""
            Noise diode mode.

            0: OFF, 1: PERIODIC, 2: PSEUDO-RANDOM

            Note: This attribute does not persist after a power cycle. A default value is included
            as a device property on the SPFRx.
        """,
    )
    def noiseDiodeMode(self):
        """Returns the noise diode mode."""
        return self.component_manager.component_state.get("noisediodemode", NoiseDiodeMode.OFF)

    @noiseDiodeMode.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def noiseDiodeMode(self, mode: NoiseDiodeMode):
        """Set the device noise diode mode."""
        self.component_manager.set_noise_diode_mode(mode)

    @attribute(
        dtype=(DevULong,),
        max_dim_x=3,
        doc="""
            Periodic noise diode pars (units are in time quanta).

            [0]: period, [1]: duty cycle, [2]: phase shift

            Note: This attribute does not persist after a power cycle. A default value is included
            as a device property on the SPFRx.
        """,
        access=AttrWriteType.READ_WRITE,
    )
    def periodicNoiseDiodePars(self):
        """Returns the device periodic noise diode pars."""
        return self.component_manager.component_state.get("periodicnoisediodepars", [])

    @periodicNoiseDiodePars.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def periodicNoiseDiodePars(self, values):
        """Set the device periodic noise diode pars."""
        self.component_manager.set_periodic_noise_diode_pars(values)

    @attribute(
        dtype=(DevULong,),
        max_dim_x=3,
        doc="""
            Pseudo random noise diode pars (units are in time quanta).

            [0]: binary polynomial, [1]: seed, [2]: dwell

            Note: This attribute does not persist after a power cycle. A default value is included
            as a device property on the SPFRx.
        """,
        access=AttrWriteType.READ_WRITE,
    )
    def pseudoRandomNoiseDiodePars(self):
        """Returns the device pseudo random noise diode pars."""
        return self.component_manager.component_state.get("pseudorandomnoisediodepars", [])

    @pseudoRandomNoiseDiodePars.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def pseudoRandomNoiseDiodePars(self, values):
        """Set the device pseudo random noise diode pars."""
        self.component_manager.set_pseudo_random_noise_diode_pars(values)

    @attribute(
        dtype=bool,
        doc="""
            Check the SAT.RM module to see if
            the k- value is locked. If not false is returned.
        """,
        access=AttrWriteType.READ,
    )
    def isKLocked(self):
        """Returns the status of the SPFRx isKLocked attribute."""
        return self.component_manager.component_state.get("isklocked", False)

    @attribute(
        dtype=bool,
        doc="""
            Spectral inversion to correct the frequency sense of the currently
            configured band with respect to the RF signal.

            Logic 0: Output signal in the same frequency sense as input.

            Logic 1: Output signal in the opposite frequency sense as input.

            Setting this attribute to true will set the
            spectrum to be flipped.

        """,
        access=AttrWriteType.READ_WRITE,
    )
    def spectralInversion(self):
        """Returns the status of the SPFRx spectralInversion attribute."""
        return self.component_manager.component_state.get("spectralinversion", False)

    @spectralInversion.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def spectralInversion(self, value):
        """Set the status of the SPFRx spectralInversion attribute."""
        spfrx_com_man = self.component_manager.sub_component_managers["SPFRX"]
        spfrx_com_man.write_attribute_value("spectralInversion", value)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ_WRITE,
        doc="""
            DSC Power Limit (kW). Note that this attribute can also be set by calling
            SetPowerMode. This value does not reflect the power limit in reality because
            the current PowerLimit(kW) is not reported as it cannot be read from the DSC.
            """,
    )
    def dscPowerLimitKw(self):
        """Returns the DSC Power Limit (Kw)."""
        return self.component_manager.component_state.get(
            "dscpowerlimitkw", DSC_MIN_POWER_LIMIT_KW
        )

    @dscPowerLimitKw.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def dscPowerLimitKw(self, value):
        """Sets the DSC Power Limit (Kw)."""
        # pylint: disable=attribute-defined-outside-init
        if DSC_MIN_POWER_LIMIT_KW <= value <= DSC_MAX_POWER_LIMIT_KW:
            self.component_manager.set_dsc_power_limit_kw(value)
        else:
            raise ValueError(
                f"Invalid value, {value}, for DSC Power Limit (kW),"
                f" valid range is [{DSC_MIN_POWER_LIMIT_KW}, {DSC_MAX_POWER_LIMIT_KW}]."
            )

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="Returns the timestamp of the last watchdog reset in unix seconds.",
    )
    def lastWatchdogReset(self):
        """Returns lastWatchdogReset."""
        return self.component_manager.component_state["lastwatchdogreset"]

    @attribute(
        dtype=float,
        access=AttrWriteType.READ_WRITE,
        doc="Sets dish manager watchdog timeout interval in seconds. "
        "By writing a value greater than 0, the watchdog will be enabled. If the watchdog "
        "is not reset within this interval, the dish will Stow on expiry of the timer. "
        "The watchdog timer can be reset by calling the `ResetWatchdog()` command. "
        "The watchdog can be disabled by writing a value less than or equal to 0.",
    )
    def watchdogTimeout(self):
        """Returns watchdogTimeout."""
        return self.component_manager.component_state["watchdogtimeout"]

    @watchdogTimeout.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def watchdogTimeout(self, value):
        """Writes watchdogTimeout."""
        self.component_manager._update_component_state(watchdogtimeout=value)
        if value <= 0:
            self.component_manager.watchdog_timer.disable()
        else:
            self.component_manager.watchdog_timer.enable(value)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="""
            The average wind speed in m/s of the last 10 minutes
            calculated from the connected weather stations.
            """,
    )
    def meanWindSpeed(self):
        """Returns the mean wind speed from connected weather stations."""
        return self.component_manager.component_state.get("meanwindspeed", -1)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="""
            The maximum wind speed in m/s of the last 3 seconds
            calculated from the connected weather stations.
            """,
    )
    def windGust(self):
        """Returns the mean wind speed over a short window from the weather stations."""
        return self.component_manager.component_state.get("windgust", -1)

    @attribute(
        dtype=bool,
        access=AttrWriteType.READ_WRITE,
        doc="""
            Flag to enable or disable auto wind stow on wind speed
            or wind gust for values exeeding the configured threshold.
            """,
    )
    def autoWindStowEnabled(self):
        """Returns the value for the auto wind stow flag."""
        # Ideally, the default should be True (pretty much like auto record on zoom).
        # This will remain False pending decision on which subsystem will monitor WMS
        return self.component_manager.component_state.get("autowindstowenabled", False)

    @autoWindStowEnabled.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def autoWindStowEnabled(self, enabled: bool):
        """Flag to toggle the auto wind stow on or off."""
        self.component_manager._update_component_state(autowindstowenabled=enabled)
        # if flag is disabled mid operation, the device might stay
        # in ALARM forever, the wind_stow_active flag should be unset
        # to allow other functions depending on its value unblocked
        if not enabled:
            self.component_manager.wind_stow_active = enabled

    @attribute(
        dtype=DscCtrlState,
        access=AttrWriteType.READ,
        doc=("DSC Control State - an aggregation of DSC Command Authority and DSC State"),
    )
    def dscCtrlState(self) -> str:
        """Returns DSC Control State."""
        return self.component_manager.component_state.get(
            "dscctrlstate", DscCtrlState.NO_AUTHORITY
        )

    @attribute(
        dtype=float,
        access=AttrWriteType.READ_WRITE,
        doc="""
            Timeout (in seconds) to be used for each action. On each action DishManager will wait
            for the timeout duration for expected subservient device attribute updates. A value
            <= 0 will disable waiting and no monitoring will occur, commands will be fanned out to
            their respective subsevient devices and then the DishManager command will return as
            COMPLETED immediately.
        """,
    )
    def actionTimeoutSeconds(self):
        """Returns actionTimeoutSeconds."""
        return self.component_manager.get_action_timeout()

    @actionTimeoutSeconds.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def actionTimeoutSeconds(self, value):
        """Sets actionTimeoutSeconds."""
        self.component_manager.set_action_timeout(value)

    @attribute(
        dtype=bool,
        access=AttrWriteType.READ_WRITE,
        doc="Status of the Band 1 SPFC LNA H polarization power state.",
    )
    def b1LnaHPowerState(self):
        """Return the Band 1 SPFC LNA H polarization power state."""
        return self.component_manager.component_state.get("b1lnahpowerstate", False)

    @b1LnaHPowerState.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def b1LnaHPowerState(self, value: bool):
        """Sets b1LnaHPowerState."""
        spf_com_man = self.component_manager.sub_component_managers["SPF"]
        self.component_manager.check_dish_mode_for_spfc_lna_power_state()
        spf_com_man.write_attribute_value("b1LnaHPowerState", value)

    @attribute(
        dtype=bool,
        access=AttrWriteType.READ_WRITE,
        doc="Status of the Band 2 SPFC LNA H polarization power state.",
    )
    def b2LnaHPowerState(self):
        """Return the Band 2 SPFC LNA H polarization power state."""
        return self.component_manager.component_state.get("b2lnahpowerstate", False)

    @b2LnaHPowerState.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def b2LnaHPowerState(self, value: bool):
        """Sets b2LnaHPowerState."""
        spf_com_man = self.component_manager.sub_component_managers["SPF"]
        self.component_manager.check_dish_mode_for_spfc_lna_power_state()
        spf_com_man.write_attribute_value("b2LnaHPowerState", value)

    @attribute(
        dtype=bool,
        access=AttrWriteType.READ_WRITE,
        doc="Status of the Band 1 SPFC LNA V polarization power state.",
    )
    def b1LnaVPowerState(self):
        """Return the Band 1 SPFC LNA V polarization power state."""
        return self.component_manager.component_state.get("b1lnavpowerstate", False)

    @b1LnaVPowerState.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def b1LnaVPowerState(self, value: bool):
        """Sets b1LnaVPowerState."""
        spf_com_man = self.component_manager.sub_component_managers["SPF"]
        self.component_manager.check_dish_mode_for_spfc_lna_power_state()
        spf_com_man.write_attribute_value("b1LnaVPowerState", value)

    @attribute(
        dtype=bool,
        access=AttrWriteType.READ_WRITE,
        doc="Status of the Band 2 SPFC LNA V polarization power state.",
    )
    def b2LnaVPowerState(self):
        """Return the Band 2 SPFC LNA V polarization power state."""
        return self.component_manager.component_state.get("b2lnavpowerstate", False)

    @b2LnaVPowerState.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def b2LnaVPowerState(self, value: bool):
        """Sets b2LnaVPowerState."""
        spf_com_man = self.component_manager.sub_component_managers["SPF"]
        self.component_manager.check_dish_mode_for_spfc_lna_power_state()
        spf_com_man.write_attribute_value("b2LnaVPowerState", value)

    @attribute(
        dtype=bool,
        access=AttrWriteType.READ_WRITE,
        doc="Status of the Band 3 SPFC LNA polarization power state.",
    )
    def b3LnaPowerState(self):
        """Return the Band 3 SPFC LNA H & V polarization power state."""
        return self.component_manager.component_state.get("b3lnapowerstate", False)

    @b3LnaPowerState.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def b3LnaPowerState(self, value: bool):
        """Sets b3LnaPowerState."""
        spf_com_man = self.component_manager.sub_component_managers["SPF"]
        self.component_manager.check_dish_mode_for_spfc_lna_power_state()
        spf_com_man.write_attribute_value("b3LnaPowerState", value)

    @attribute(
        dtype=bool,
        access=AttrWriteType.READ_WRITE,
        doc="Status of the Band 4 SPFC LNA H & V polarization power state.",
    )
    def b4LnaPowerState(self):
        """Return the Band 4 SPFC LNA H & V polarization power state."""
        return self.component_manager.component_state.get("b4lnapowerstate", False)

    @b4LnaPowerState.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def b4LnaPowerState(self, value: bool):
        """Sets b4LnaPowerState."""
        spf_com_man = self.component_manager.sub_component_managers["SPF"]
        self.component_manager.check_dish_mode_for_spfc_lna_power_state()
        spf_com_man.write_attribute_value("b4LnaPowerState", value)

    @attribute(
        dtype=bool,
        access=AttrWriteType.READ_WRITE,
        doc="Status of the Band 5a SPFC LNA H & V polarization power state.",
    )
    def b5aLnaPowerState(self):
        """Return the Band 5a SPFC LNA H polarization power state."""
        return self.component_manager.component_state.get("b5alnapowerstate", False)

    @b5aLnaPowerState.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def b5aLnaPowerState(self, value: bool):
        """Sets b5aLnaPowerState."""
        spf_com_man = self.component_manager.sub_component_managers["SPF"]
        self.component_manager.check_dish_mode_for_spfc_lna_power_state()
        spf_com_man.write_attribute_value("b5aLnaPowerState", value)

    @attribute(
        dtype=bool,
        access=AttrWriteType.READ_WRITE,
        doc="Status of the Band 5b SPFC LNA H & V polarization power state.",
    )
    def b5bLnaPowerState(self):
        """Return the Band 5b SPFC LNA H & V polarization power state."""
        return self.component_manager.component_state.get("b5blnapowerstate", False)

    @b5bLnaPowerState.write
    @controlled_write()
    @time_tango_write()
    @log_tango_attr_write()
    def b5bLnaPowerState(self, value: bool):
        """Sets b5bLnaPowerState."""
        spf_com_man = self.component_manager.sub_component_managers["SPF"]
        self.component_manager.check_dish_mode_for_spfc_lna_power_state()
        spf_com_man.write_attribute_value("b5bLnaPowerState", value)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="Reports the current output frequency of the B5DC PLL in GHz. "
        "The default value is 11.1 GHz.",
    )
    def rfcmFrequency(self) -> float:
        """Reflect the PLL output frequency in GHz."""
        return self.component_manager.component_state.get("rfcmfrequency", 0.0)

    @attribute(
        dtype=B5dcPllState,
        access=AttrWriteType.READ,
        doc="Reports the lock status of the B5DC RF Control Module (RFCM) PLL."
        "Returns B5dcPllState enum indicating if locked or lock lost.",
    )
    def rfcmPllLock(self):
        """Return the Phase lock loop state."""
        return self.component_manager.component_state.get("rfcmplllock", B5dcPllState.NOT_LOCKED)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="Reports the current attenuation setting for the Horizontal (H) polarization "
        "on the B5DC RF Control Module (RFCM). Value is in dB.",
    )
    def rfcmHAttenuation(self):
        """Return the rfcmHAttenuation."""
        return self.component_manager.component_state.get("rfcmhattenuation", 0.0)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="Reports the current attenuation setting for the Vertical (V) polarization "
        "on the B5DC RF Control Module (RFCM). Value is in dB.",
    )
    def rfcmVAttenuation(self):
        """Return the rfcmVAttenuation."""
        return self.component_manager.component_state.get("rfcmvattenuation", 0.0)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="Reports the current flowing through the clock photodiode "
        "in the B5DC. Value is in milliamperes (mA).",
    )
    def clkPhotodiodeCurrent(self):
        """Return the clkPhotodiodeCurrent."""
        return self.component_manager.component_state.get("clkphotodiodecurrent", 0.0)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="Reports the input RF power level for the Horizontal (H) polarization "
        "measured at the B5DC RF Control Module (RFCM). Value is in dBm.",
    )
    def hPolRfPowerIn(self):
        """Return the hPolRfPowerIn."""
        return self.component_manager.component_state.get("hpolrfpowerin", 0.0)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="Reports the input RF power level for the Vertical (V) polarization "
        "measured at the B5DC RF Control Module (RFCM). Value is in dBm.",
    )
    def vPolRfPowerIn(self):
        """Return the vPolRfPowerIn."""
        return self.component_manager.component_state.get("vpolrfpowerin", 0.0)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="Reports the output RF power level for the Horizontal (H) polarization "
        "measured at the B5DC RF Control Module (RFCM). Value is in dBm.",
    )
    def hPolRfPowerOut(self):
        """Return the hPolRfPowerOut."""
        return self.component_manager.component_state.get("hpolrfpowerout", 0.0)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="Reports the output RF power level for the Vertical (V) polarization "
        "measured at the B5DC RF Control Module (RFCM). Value is in dBm.",
    )
    def vPolRfPowerOut(self):
        """Return the vPolRfPowerOut sensor value."""
        return self.component_manager.component_state.get("vpolrfpowerout", 0.0)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="Reports the temperature of the B5DC RF Control Module (RFCM) "
        "RF Printed Circuit Board (PCB). Value is in degrees Celsius.",
    )
    def rfTemperature(self):
        """Return the of the RFCM RF PCB in deg."""
        return self.component_manager.component_state.get("rftemperature", 0.0)

    @attribute(
        dtype=float,
        access=AttrWriteType.READ,
        doc="Reports the temperature of the B5DC RF Control Module (RFCM) "
        "Power Supply Unit (PSU) PCB. Value is in degrees Celsius.",
    )
    def rfcmPsuPcbTemperature(self):
        """Return the temperature of the RFCM PSU PCB in deg."""
        return self.component_manager.component_state.get("rfcmpsupcbtemperature", 0.0)

    @attribute(
        dtype=str,
        access=AttrWriteType.READ,
        doc="Report the current DSC safety status as a semicolon-delimited list. "
        "Reports 'OK' if no safety statuses are present.",
    )
    def dscSafetyStatuses(self):
        """Return the aggregated safety statuses from the DSC."""
        return self.component_manager.component_state.get("dscsafetystatus", "")

    @attribute(
        dtype=str,
        access=AttrWriteType.READ,
        doc="Report the current DSC warning as a semicolon-delimited list. Reports 'OK' if no "
        "warnings are present.",
    )
    def dscWarningStatuses(self):
        """Return the aggregated warning statuses from the DSC."""
        return self.component_manager.component_state.get("dscwarningstatus", "")

    @attribute(
        dtype=str,
        access=AttrWriteType.READ,
        doc="Report the current DSC errors as a semicolon-delimited list. Reports 'OK' if no "
        "errors are present.",
    )
    def dscErrorStatuses(self):
        """Return the aggregated error statuses from the DSC."""
        return self.component_manager.component_state.get("dscerrorstatus", "")

    @attribute(
        dtype=SPFHealthState,
        access=AttrWriteType.READ,
        doc="The Band 1 healthState as reported by the SPF controller.",
    )
    def spfcB1HealthState(self):
        """Return the Band 1 healthState as reported by the SPF controller."""
        return self.component_manager.component_state.get("b1healthstate", SPFHealthState.UNKNOWN)

    @attribute(
        dtype=SPFHealthState,
        access=AttrWriteType.READ,
        doc="The Band 2 healthState as reported by the SPF controller.",
    )
    def spfcB2HealthState(self):
        """Return the Band 2 healthState as reported by the SPF controller."""
        return self.component_manager.component_state.get("b2healthstate", SPFHealthState.UNKNOWN)

    @attribute(
        dtype=SPFHealthState,
        access=AttrWriteType.READ,
        doc="The Band 345 healthState as reported by the SPF controller.",
    )
    def spfcB345HealthState(self):
        """Return the Band 345 healthState as reported by the SPF controller."""
        return self.component_manager.component_state.get(
            "b345healthstate", SPFHealthState.UNKNOWN
        )

    # --------
    # Commands
    # --------
    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @command(
        doc_in="Abort currently executing long running command(s) on DishManager and empty "
        "the queue. Use AbortScan to also stop dish movement and transition dishMode to "
        "STANDBY_FP. For details consult DishManager documentation",
        doc_out="[ResultCode.STARTED][Command ID]",
        display_level=DispLevel.OPERATOR,
        dtype_out="DevVarLongStringArray",
        fisallowed="_AbstractLRCMixin__is_Abort_allowed",
    )
    def Abort(self) -> DevVarLongStringArrayType:
        """Abort any executing long running command(s) and empty the queue.

        Abort is itself a long running command that is executed immediately.

        :return: A tuple containing ResultCode.STARTED and the unique ID of the command
        """
        return self.execute_Abort()

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @command(
        doc_in="Abort currently executing long running command(s) on DishManager, then stop "
        "dish movement and transition dishMode to STANDBY_FP. In MAINTENANCE mode, or when "
        "controlMode is not MONITOR_AND_CONTROL, only the long running commands are aborted. "
        "For details consult DishManager documentation",
        doc_out="[ResultCode.STARTED][Command ID]",
        display_level=DispLevel.OPERATOR,
        dtype_out="DevVarLongStringArray",
        fisallowed="_AbstractLRCMixin__is_Abort_allowed",
    )
    def AbortScan(self) -> DevVarLongStringArrayType:
        """Abort any executing long running command(s), then run the abort sequence.

        AbortScan is itself a long running command that is executed immediately.

        :return: A tuple containing ResultCode.STARTED and the unique ID of the command,
            or ResultCode.REJECTED if an AbortScan is already in progress.
        """
        return self.execute_AbortScan()

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in="DevString",
        doc_in="""The command accepts a JSON string containing data to configure the SPFRx.
        The JSON structure is as follows:
        {
            "receiver_band": <string>,
            "band5_downconversion_subband or sub_band": <string>,
            "spfrx_processing_parameters": {
                "dishes": List[<string>],
                "sync_pps":  <bool>,
                "attenuation_pol_x": <float>,
                "attenuation_pol_y": <float>,
                "attenuation_1_pol_x": <float>,
                "attenuation_1_pol_y": <float>,
                "attenuation_2_pol_x": <float>,
                "attenuation_2_pol_y": <float>,
                "saturation_threshold": <float>,
                "noise_diode": {
                    "pseudo_random": {
                        "binary_polynomial": <long>,
                        "seed": <long>,
                        "dwell": <long>,
                    },
                    "periodic": {
                        "period": <long>,
                        "duty_cycle": <long>,
                        "phase_shift": <long>,
                    }
                }
            }
        }
        where 'receiver_band', 'dishes' and 'sync_pps' are mandatory fields. when 'receiver_band'
        is set to '5b', the 'band5_downconversion_subband or sub_band'field is mandatory.
        The 'dishes' field is a list of dish names that the SPFRx should be configured for,
        if 'all' is specified in the list, the SPFRx will be configured for all dishes.
        """,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def ConfigureBand(self, json_string) -> TaskFunctionType:
        """Configure band according to JSON string supplied.

                This command triggers the Dish to transition to the CONFIG Dish
                Element Mode, re-applies the associated
                band<n>pointingmodelparams, and returns to the caller.
        .

                :return: A tuple containing a return code and a string
                    message indicating status.
        """
        return partial(self.component_manager.configure_band_with_json, json_string)

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=bool,
        doc_in="If the synchronise argument is True, the SPFRx FPGA is instructed to synchronise "
        "its internal flywheel 1PPS to the SAT-1PPS for the ADC that is applicable to the band "
        "being configured, and the band counters are reset. (Should be default to False).",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def ConfigureBand1(self, synchronise) -> TaskFunctionType:
        """This command triggers the Dish to transition to the CONFIG Dish
        Element Mode, re-applies the associated band<n>pointingmodelparams,
        and returns to the caller. To configure the Dish to
        operate in frequency band 1 and re-apply the last updated
        band1pointingmodelparams. On completion of the band
        configuration, Dish will automatically transition to Dish
        mode OPERATE.

        :return: A tuple containing a return code and a string
            message indicating status.
        """
        return partial(self.component_manager.configure_band_cmd, Band.B1, synchronise)

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=bool,
        doc_in="If the synchronise argument is True, the SPFRx FPGA is instructed to synchronise "
        "its internal flywheel 1PPS to the SAT-1PPS for the ADC that is applicable to the band "
        "being configured, and the band counters are reset. (Should be default to False).",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def ConfigureBand2(self, synchronise) -> TaskFunctionType:
        """Implemented as a Long Running Command.

        This command triggers the Dish to transition to the CONFIG Dish
        Element Mode, re-applies the associated band<n>pointingmodelparams,
        and returns to the caller. To configure the Dish to
        operate in frequency band 2 and re-apply the last updated
        band2pointingmodelparams. On completion of the band
        configuration, Dish will automatically transition to Dish
        mode OPERATE.

        :return: A tuple containing a return code and a string
            message indicating status.
        """
        return partial(self.component_manager.configure_band_cmd, Band.B2, synchronise)

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=bool,
        doc_in="If the synchronise argument is True, the SPFRx FPGA is instructed to synchronise "
        "its internal flywheel 1PPS to the SAT-1PPS for the ADC that is applicable to the band "
        "being configured, and the band counters are reset. (Should be default to False).",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def ConfigureBand3(self, synchronise) -> TaskFunctionType:
        """This command triggers the Dish to transition to the CONFIG Dish
        Element Mode, re-applies the associated band<n>pointingmodelparams,
        and returns to the caller. To configure the Dish to
        operate in frequency band 3 and re-apply the last updated
        band2pointingmodelparams. On completion of the band
        configuration, Dish will automatically transition to Dish
        mode OPERATE.
        """
        return partial(self.component_manager.configure_band_cmd, Band.B3, synchronise)

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=bool,
        doc_in="If the synchronise argument is True, the SPFRx FPGA is instructed to synchronise "
        "its internal flywheel 1PPS to the SAT-1PPS for the ADC that is applicable to the band "
        "being configured, and the band counters are reset. (Should be default to False).",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def ConfigureBand4(self, synchronise) -> TaskFunctionType:
        """This command triggers the Dish to transition to the CONFIG Dish
        Element Mode, re-applies the associated band<n>pointingmodelparams,
        and returns to the caller. To configure the Dish to
        operate in frequency band 4 and re-apply the last updated
        band4pointingmodelparams. On completion of the band
        configuration, Dish will automatically transition to Dish
        mode OPERATE.
        """
        return partial(self.component_manager.configure_band_cmd, Band.B4, synchronise)

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=bool,
        doc_in="If the synchronise argument is True, the SPFRx FPGA is instructed to synchronise "
        "its internal flywheel 1PPS to the SAT-1PPS for the ADC that is applicable to the band "
        "being configured, and the band counters are reset. (Should be default to False).",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def ConfigureBand5a(self, synchronise) -> TaskFunctionType:
        """This command triggers the Dish to transition to the CONFIG Dish
        Element Mode, re-applies the associated band<n>pointingmodelparams,
        and returns to the caller. To configure the Dish to
        operate in frequency band 5a and re-apply the last updated
        band5apointingmodelparams. On completion of the band
        configuration, Dish will automatically transition to Dish
        mode OPERATE.
        """
        return partial(self.component_manager.configure_band_cmd, Band.B5a, synchronise)

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=bool,
        doc_in="If the synchronise argument is True, the SPFRx FPGA is instructed to synchronise "
        "its internal flywheel 1PPS to the SAT-1PPS for the ADC that is applicable to the band "
        "being configured, and the band counters are reset. (Should be default to False).",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def ConfigureBand5b(self, synchronise) -> TaskFunctionType:
        """This command triggers the Dish to transition to the CONFIG Dish
        Element Mode, re-applies the associated band<n>pointingmodelparams,
        and returns to the caller. To configure the Dish to
        operate in frequency band 5b and re-apply the last updated
        band5bpointingmodelparams. On completion of the band
        configuration, Dish will automatically transition to Dish
        mode OPERATE.
        """
        return partial(self.component_manager.configure_band_cmd, Band.B5b, synchronise)

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=None,
        doc_in="Used by DVS for their KU band, sets IndexerPosition.B6 (7) on the DSC.",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def ConfigureBand6(self) -> TaskFunctionType:
        """This command triggers the dish structure controller to transition to band 6."""
        return self.component_manager.configure_band_six_cmd

    @record_command
    @log_tango_command()
    @fast_command(dtype_in=None, dtype_out=None, display_level=DispLevel.OPERATOR)
    def FlushCommandQueue(self):
        """Flushes the queue of time stamped commands."""
        raise NotImplementedError

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @fast_command(
        dtype_in=str,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="DishManager records the scanID for an ongoing scan.",
    )
    def Scan(self, scanid) -> DevVarLongStringArrayType:
        """The Dish records the scanID for an ongoing scan.

        :param args: the scanID in string format
        """
        self._scan_id = scanid
        self.push_change_event("scanID", self._scan_id)
        self.push_archive_event("scanID", self._scan_id)
        return ([ResultCode.OK], [f"Scan ID set to {self._scan_id}"])

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @fast_command(
        dtype_in=None,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="This command clears out the scanID from DishManager.",
    )
    def EndScan(self) -> DevVarLongStringArrayType:
        """This command clears out the scan_id."""
        self._clear_scan_id()
        return ([ResultCode.OK], ["Scan ID cleared"])

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        check_dish_mode=False,
        dtype_in=None,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in=(
            "Downloads the latest TZ data file from the URL configured in the "
            "TZ_DATA_URL environment variable and uploads it to SPFRx."
        ),
    )
    def UpdateTZData(self) -> TaskFunctionType:
        """Download the latest TZ data file and upload it to SPFRx.

        The URL of the file to download is read from the ``TZ_DATA_URL`` environment
        variable. The downloaded file is base64 encoded and forwarded to SPFRx
        via its ``UpdateTZData`` command.
        """
        return self._component_manager.update_tz_data

    @record_command(record_mode=True)
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=None,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="This command triggers the Dish to transition to the MAINTENANCE Dishmode.",
    )
    def SetMaintenanceMode(self) -> TaskFunctionType:
        """This command triggers the Dish to transition to the MAINTENANCE
        Dish Element Mode, and returns to the caller. To go into a state
        that is safe to approach the Dish by a maintainer, and to enable the
        Engineering interface to allow direct access to low level control and
        monitoring by engineers and maintainers. This mode will also enable
        engineers and maintainers to upgrade SW and FW. Dish also enters this
        mode when an emergency stop button is pressed.
        """
        return self._component_manager.set_maintenance_mode

    @record_command(record_mode=True)
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=None,
        doc_in="SetOperateMode is a deprecated command, it is recommended to use ConfigureBand "
        "or ConfigureBand<N> command instead to trigger the transition to OPERATE dish mode. ",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def SetOperateMode(self) -> TaskFunctionType:
        """Deprecated command.

        This command initiates the transition to OPERATE dish mode. This command will trigger
        the transition from STANDBY_FP to OPERATE dish mode as an alternative
        to using the ConfigureBand or ConfigureBand<N> command.

        :return: A tuple containing a return code and a string
            message indicating status.
        """
        return self._component_manager.set_operate_mode

    @record_command(record_mode=True)
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=None,
        doc_in="This command triggers the Dish to transition to the STANDBY‐LP Dishmode.",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def SetStandbyLPMode(self) -> TaskFunctionType:
        """Implemented as a Long Running Command.

        This command triggers the Dish to transition to the STANDBY-LP Dish
        Element Mode, and returns to the caller. Standby_LP is the default
        mode when the Dish is configured for low power consumption, and is
        the mode wherein Dish ends after a start-up procedure.
        All subsystems go into a low power state to power only the essential
        equipment. Specifically the Helium compressor will be set to a low
        power consumption, and the drives will be disabled. When issued a
        STOW command while in LOW power, the DS controller should be
        able to turn the drives on, stow the dish and turn the drives off
        again. The purpose of this mode is to enable the observatory to
        perform power management (load curtailment), and also to conserve
        energy for non-operating dishes.

        :return: A tuple containing a return code and a string
            message indicating status.
        """
        return self.component_manager.set_standby_lp_mode

    @record_command(record_mode=True)
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=None,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="This command triggers the Dish to transition to the STANDBY‐FP Dishmode.",
    )
    def SetStandbyFPMode(self) -> TaskFunctionType:
        """Implemented as a Long Running Command.

        This command triggers the Dish to transition to the STANDBY‐FP Dish
        Element Mode, and returns to the caller.
        To prepare all subsystems for active observation, once a command is
        received by TM to go to the FULL_POWER mode.

        :return: A tuple containing a return code and a string
            message indicating status.
        """
        return self.component_manager.set_standby_fp_mode

    @record_command(record_mode=True)
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @fast_command(
        dtype_in=None,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="This command triggers the Dish to transition to STOW.",
    )
    def SetStowMode(self) -> DevVarLongStringArrayType:
        """Implemented as a Fast Command.

        This command immediately triggers the Dish to transition to STOW dish mode.
        It subsequently aborts all queued LRC tasks. It points the dish in a  direction
        that minimises the wind loads on the structure, for survival in strong wind conditions.
        The Dish is able to observe in the STOW position, for the purpose of transient detection.

        :return: A tuple containing a return code and a string
            message indicating status.
        """
        # Handle the exit from maintenance mode if the dish is in maintenance mode.
        if self.component_manager.component_state["dishmode"] == DishMode.MAINTENANCE:
            self.component_manager.handle_exit_maintenance_mode_transition()

        result_code, message = self.component_manager.set_stow_mode()

        # cancel any LRCs
        self.execute_Abort()

        return ([result_code], [message])

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in="DevVarFloatArray",
        doc_in="Slew to Az/EL: [0]: Azimuth\n[1]: Elevation",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def Slew(self, values) -> TaskFunctionType:
        """Trigger the Dish to start moving to the commanded (Az,El) position.

        :param argin: the az, el for the pointing in stringified json format

        :return: A tuple containing a return code and a string
            message indicating status.
        """
        return partial(self.component_manager.slew, values)

    @record_command
    @log_tango_command()
    @fast_command(
        dtype_in=None, dtype_out=None, display_level=DispLevel.OPERATOR, doc_in="Not Implemented."
    )
    def Synchronise(self):
        """Reset configured band sample counters. Command only valid in
        SPFRx OPERATE mode.
        """
        raise NotImplementedError

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=None,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="Executes TrackStart on the DSC.",
    )
    def Track(self) -> TaskFunctionType:
        """Implemented as a Long Running Command.

        When the Track command is received the Dish will start tracking the
        commanded positions.
        The pointingState attribute will report SLEW while the Dish is settling
        onto a target and is still not within the specified pointing accuracy.
        As soon as the pointing accuracy is within specifications, the
        pointingState attribute will report TRACK.
        Track data source (TABLE-A, TABLE-B, POLY) used for tracking is pre‐
        configured using trackProgramMode attribute.
        Tracking using program table (A, B) is pre‐configured using the
        following attributes:
        1. trackInterpolationMode: to select type of
        interpolation, Newton (default) or Spline.
        2. programTrackTable: to load program table data
        (Az,El,timestamp sets) on selected ACU table
        3. trackTableLoadMode: to add/append/reset track table data

        :return: A tuple containing a return code and a string
            message indicating status.
        """
        return self.component_manager.track_cmd

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        dtype_in=None,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="Executes TrackStop on the DSC.",
    )
    def TrackStop(self) -> TaskFunctionType:
        """Implemented as a Long Running Command.

        When the TrackStop command is received the Dish will stop moving
        but will not apply brakes.

        :return: A tuple containing a return code and a string
            message indicating status.
        """
        return self.component_manager.track_stop_cmd

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        check_dish_mode=False,
        dtype_in=(float,),
        dtype_out="DevVarLongStringArray",
        doc_in="""
            Load (global) static tracking offsets.

            The offset is loaded immediately and is not cancelled
            between tracks. The static offset introduces a positional adjustment to facilitate
            reference pointing and the five-point calibration. The static offsets are added the
            output of the interpolator before the correction of the static pointing model.

            Note: If the static pointing correction is switched off, the static offsets remain as
            an offset to the Azimuth and Elevation positions and need to be set to zero manually.

            Static offset parameters are:
            [0] Off_Xel, [1] Off_El
        """,
    )
    def TrackLoadStaticOff(self, values) -> TaskFunctionType:
        """Loads the given static pointing model offsets.

        :return: A tuple containing a return code and a string
            message indicating status.
        """
        return partial(self.component_manager.track_load_static_off, values)

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @fast_command(
        dtype_in="DevLong64",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="Set the K value on the SPFRx.",
    )
    def SetKValue(self, value) -> DevVarLongStringArrayType:
        """This command sets the kValue on SPFRx.
        Note that it will only take effect after
        SPFRx has been restarted.
        """
        result_code, msg = self.component_manager.set_kvalue(value)
        return ([result_code], [msg])

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @fast_command(
        dtype_in="DevString",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="""Reset connections between the Dish Manager and a sub-device.

        :param device_name: sub-device to reconnect [SPF, SPFRX, DS, B5DC]
        """,
    )
    def ResetComponentConnection(
        self, value: Literal["DS", "SPF", "SPFRX", "B5DC"]
    ) -> DevVarLongStringArrayType:
        """This command Reset the connections to sub devices."""
        return_code, message = self.component_manager.reset_subservient_dev_connections(value)
        return ([return_code], [message])

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @fast_command(
        dtype_in=int,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="""Set the frequency on the band 5 down converter.

        :param frequency: frequency to set [B5dcFrequency.F_11_1_GHZ(1),
        B5dcFrequency.F_13_2_GHZ(2) or B5dcFrequency.F_13_86_GHZ(3)]
        """,
    )
    def SetFrequency(self, value) -> DevVarLongStringArrayType:
        """Set the frequency on the band 5 down converter."""
        result_code, message = self.component_manager.set_frequency(value)
        return ([result_code], [message])

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @fast_command(
        dtype_in=int,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="""Set the vertical polarization attenuation on the band 5 down converter.

        :param attenuation_db: value to set in dB [0-31dB]
        """,
    )
    def SetVPolAttenuation(self, value) -> DevVarLongStringArrayType:
        """Set the vertical polarization attenuation on the band 5 down converter."""
        result_code, message = self.component_manager.set_v_pol_attenuation(value)
        return ([result_code], [message])

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @fast_command(
        dtype_in=int,
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="""Set the horizontal polarization attenuation on the band 5 down converter.

        :param attenuation_db: value to set in dB [0-31dB]
        """,
    )
    def SetHPolAttenuation(self, value) -> DevVarLongStringArrayType:
        """Set the horizontal polarization attenuation on the band 5 down converter."""
        result_code, message = self.component_manager.set_h_pol_attenuation(value)
        return ([result_code], [message])

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @fast_command(
        dtype_in="DevString",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="""The command accepts a JSON input (value) containing data to update a particular
        band's (b1-b5b). The following 18 coefficients need to be within the JSON object:
            [0] IA, [1] CA, [2] NPAE, [3] AN, [4] AN0, [5] AW, [6] AW0, [7] ACEC, [8] ACES,
            [9] ABA, [10] ABphi, [11] IE, [12] ECEC, [13] ECES, [14] HECE4,
            [15] HESE4, [16] HECE8, [17] HESE8.

        The command only looks for the antenna, band and coefficients
        - everything else is ignored. A typical structure would be:
            "interface": "...",
            "antenna": "....",
            "band": "Band_...",
            "attrs": {...},
            "coefficients": {
                "IA": {...},
                ...
                "HESE8":{...}
            },
            "rms_fits": {
                "xel_rms": {...},
                "el_rms": {...},
                "sky_rms": {...}
            }
        }""",
    )
    def ApplyPointingModel(self, value) -> DevVarLongStringArrayType:
        """Updates a band's coefficient parameters with a given JSON input.
        Note, all 18 coefficients need to be present in the JSON object,the Dish ID
        should be correct, the appropriate unit should be present and coefficient values
        should be in range. Each time the command is called all parameters will get
        updated not just the ones that have been modified.
        """
        self._last_commanded_pointing_params = value
        result_code, msg = self.component_manager.apply_pointing_model(value)
        return ([result_code], [msg])

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @command(
        dtype_in=None,
        dtype_out=str,
        display_level=DispLevel.OPERATOR,
        doc_out=("Retrieve the states of SPF, SPFRx and DS as DishManager sees it."),
    )
    def GetComponentStates(self):
        """Get the current component states of subservient devices.

        Subservient devices constiture SPF, SPFRx, DS and WMS. Used for debugging.
        """
        component_states = {}
        for (
            device,
            component_state,
        ) in self.component_manager.sub_component_managers.items():
            component_states[device] = component_state._component_state
        component_states["DM"] = self.component_manager._component_state
        return json.dumps(str(component_states))

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @fast_command(
        requires_control=False,
        dtype_in=None,
        dtype_out=None,
        display_level=DispLevel.OPERATOR,
        doc_in=(
            "Sync each subservient device componentstate with the dish manager component state."
        ),
    )
    def SyncComponentStates(self) -> None:
        """Sync each subservient device component state with its tango device
        to refresh the dish manager component state.
        """
        self.component_manager.sync_component_states()

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @fast_command(
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
        doc_in="This command resets the watchdog timer. "
        "`lastWatchdogReset` attribute will be updated with the unix timestamp. "
        "By default, the watchdog timer is disabled and can be enabled by setting the "
        "`watchdogTimeout` attribute to a value greater than 0.",
        doc_out="Returns a DevVarLongStringArray with the return code and message.",
    )
    def ResetWatchdogTimer(self) -> DevVarLongStringArrayType:
        """This command resets the watchdog timer."""
        value = datetime.now().timestamp()
        try:
            self.component_manager.watchdog_timer.reset()
        except WatchdogTimerInactiveError:
            if (
                self.component_manager.component_state["dishmode"] == DishMode.STOW
                and self.component_manager.component_state["watchdogtimeout"] > 0
            ):
                return (
                    [ResultCode.FAILED],
                    ["Watchdog timer is not active when dish is in STOW mode."],
                )
            else:
                return ([ResultCode.FAILED], ["Watchdog timer is not active."])
        self.component_manager._update_component_state(lastwatchdogreset=value)
        return (
            [ResultCode.OK],
            [f"Watchdog timer reset at {value}s"],
        )

    @record_command
    @InfoIt(show_args=False, show_kwargs=False, show_ret=True)
    @log_tango_command()
    @fast_command(
        dtype_in=None,
        doc_in="""This command resets the program track table on the controller""",
        dtype_out="DevVarLongStringArray",
        display_level=DispLevel.OPERATOR,
    )
    def ResetTrackTable(self) -> DevVarLongStringArrayType:
        """Resets the program track table on the controller.

        Track table is cleared on the controller in RESET load mode
        """
        result_code, message = self.component_manager.reset_track_table()
        if result_code == ResultCode.OK:
            self._program_track_table = message
            self.push_change_event("programTrackTable", message)
            self.push_archive_event("programTrackTable", message)
            return ([ResultCode.OK], ["programTrackTable successfully reset"])
        return ([result_code], [message])

    @record_command
    @InfoIt(show_args=True, show_kwargs=True, show_ret=True)
    @log_tango_command()
    @slow_command(
        check_dish_mode=False,
        dtype_in=None,
        dtype_out="DevVarLongStringArray",
        doc_in=(
            "Clear the interlock status once interlocks or E-Stops have been"
            " cleared on the dish structure controller"
        ),
    )
    def InterlockAck(self) -> TaskFunctionType:
        """Clear the interlock status once interlocks or E-Stops have been cleared on the DSC.

        :return: A tuple containing a return code and a string
            message indicating status.
        """
        return self.component_manager.interlock_acknowledge


def main(args=None, **kwargs):
    """Launch a DishManager device."""
    return run((DishManager,), args=args, **kwargs)


if __name__ == "__main__":
    main()
