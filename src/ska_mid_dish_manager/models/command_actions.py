"""Module containing the fanned out command actions."""

import json
import logging
from typing import Callable, Optional, Tuple

import tango
from ska_control_model import AdminMode, ResultCode  # ty: ignore[deprecated]
from ska_mid_dish_dcp_lib.device.b5dc_device_mappings import B5dcFrequency

from ska_mid_dish_manager.component_managers.ds_cm import DSComponentManager
from ska_mid_dish_manager.models.action_handlers import (
    Action,
    ActionHandler,
    SequentialActionHandler,
)
from ska_mid_dish_manager.models.constants import (
    AP_MAINTENANCE_CMD_TIMEOUT,
    DEFAULT_ACTION_TIMEOUT_S,
    DSC_MIN_POWER_LIMIT_KW,
    INDEXER_POS_TIMEOUT,
    OPERATOR_TAG,
    SPFRX_BAND_WAIT_TIME,
    SPFRX_CONFIG_WAIT_TIME,
    SPFRX_OPERATE_WAIT_TIME,
)
from ska_mid_dish_manager.models.dish_enums import (
    Band,
    DishMode,
    DscCmdAuthType,
    DscCtrlState,
    DSOperatingMode,
    DSPowerState,
    IndexerPosition,
    PointingState,
    SPFOperatingMode,
    SPFRxOperatingMode,
)
from ska_mid_dish_manager.models.fanned_out_command import (
    FannedOutTangoCommand,
    FannedOutTangoLongRunningCommand,
    FannedOutWaitForState,
)


# -------------------------
# Concrete Actions
# -------------------------
class SetStandbyLPModeAction(Action):
    """Transition the dish to STANDBY_LP mode."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        super().__init__(
            logger,
            dish_manager_cm,
            timeout_s,
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )

        spf_command = FannedOutTangoCommand(
            logger=self.logger,
            device="SPF",
            command_name="SetStandbyLPMode",
            device_component_manager=self.dish_manager_cm.sub_component_managers["SPF"],
            command_argument=None,
            awaited_component_state={"operatingmode": SPFOperatingMode.STANDBY_LP},
            progress_callback=self.progress_callback,
            is_device_ignored=self.dish_manager_cm.is_device_ignored("SPF"),
        )

        spfrx_command = FannedOutTangoCommand(
            logger=self.logger,
            device="SPFRX",
            command_name="SetStandbyMode",
            device_component_manager=self.dish_manager_cm.sub_component_managers["SPFRX"],
            command_argument=None,
            awaited_component_state={"operatingmode": SPFRxOperatingMode.STANDBY},
            progress_callback=self.progress_callback,
            is_device_ignored=self.dish_manager_cm.is_device_ignored("SPFRX"),
        )

        ds_command = FannedOutTangoLongRunningCommand(
            logger=self.logger,
            device="DS",
            command_name="SetStandbyMode",
            device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
            command_argument=None,
            awaited_component_state={
                "operatingmode": DSOperatingMode.STANDBY,
                "powerstate": DSPowerState.LOW_POWER,
            },
            progress_callback=self.progress_callback,
        )

        self._handler = ActionHandler(
            self.logger,
            "SetStandbyLPMode",
            [spf_command, spfrx_command, ds_command],
            # use _dish_manager_cm._component_state to pass the dict by reference
            # _dish_manager_cm.component_state will use the tango base property which will do a
            # deep copy
            component_state=self.dish_manager_cm._component_state,
            awaited_component_state={"dishmode": DishMode.STANDBY_LP},
            action_on_success=self.action_on_success,
            action_on_failure=self.action_on_failure,
            waiting_callback=self.waiting_callback,
            progress_callback=self.progress_callback,
            timeout_s=self.timeout_s,
        )

    def execute(
        self, task_abort_event, completed_response_msg: str = ""
    ) -> Tuple[ResultCode, str]:
        if not self.dish_manager_cm.is_device_ignored("SPFRX"):
            spfrx_cm = self.dish_manager_cm.sub_component_managers["SPFRX"]
            if spfrx_cm._component_state["adminmode"] == AdminMode.ENGINEERING:  # ty: ignore[deprecated]
                try:
                    spfrx_cm.write_attribute_value("adminmode", AdminMode.ONLINE)  # ty: ignore[deprecated]
                except tango.DevFailed:
                    self._handler._trigger_failure(
                        task_abort_event,
                        "Failed to transition SPFRx from AdminMode ENGINEERING to ONLINE",
                    )
                    return (
                        ResultCode.FAILED,
                        "Failed to transition SPFRx from AdminMode ENGINEERING to ONLINE",
                    )

        return super().execute(task_abort_event, completed_response_msg)


class SetStandbyFPModeAction(Action):
    """Transition the dish to STANDBY_FP mode."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        super().__init__(
            logger,
            dish_manager_cm,
            timeout_s,
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )
        ds_set_standby_mode = FannedOutTangoLongRunningCommand(
            logger=self.logger,
            device="DS",
            command_name="SetStandbyMode",
            device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
            awaited_component_state={"operatingmode": DSOperatingMode.STANDBY},
            progress_callback=self.progress_callback,
            is_device_ignored=self.dish_manager_cm.is_device_ignored("DS"),
        )
        # Action to set the power mode of DS to Full Power
        dsc_power_limit = dish_manager_cm._component_state.get(
            "dscpowerlimitkw", DSC_MIN_POWER_LIMIT_KW
        )
        ds_set_full_power_mode = FannedOutTangoLongRunningCommand(
            logger=self.logger,
            device="DS",
            command_name="SetPowerMode",
            command_argument=[False, dsc_power_limit],
            device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
            awaited_component_state={"powerstate": DSPowerState.FULL_POWER},
            progress_callback=self.progress_callback,
            is_device_ignored=self.dish_manager_cm.is_device_ignored("DS"),
        )
        spf_set_operate_mode = FannedOutTangoCommand(
            logger=self.logger,
            device="SPF",
            command_name="SetOperateMode",
            command_argument=None,
            device_component_manager=self.dish_manager_cm.sub_component_managers["SPF"],
            awaited_component_state={"operatingmode": SPFOperatingMode.OPERATE},
            progress_callback=self.progress_callback,
            is_device_ignored=self.dish_manager_cm.is_device_ignored("SPF"),
        )
        self._handler = ActionHandler(
            self.logger,
            "SetStandbyFPMode",
            [ds_set_standby_mode, ds_set_full_power_mode, spf_set_operate_mode],
            # use _dish_manager_cm._component_state to pass the dict by reference
            # _dish_manager_cm.component_state will use the tango base property which will do a
            # deep copy
            component_state=self.dish_manager_cm._component_state,
            awaited_component_state={"dishmode": DishMode.STANDBY_FP},
            action_on_success=self.action_on_success,
            action_on_failure=self.action_on_failure,
            waiting_callback=self.waiting_callback,
            progress_callback=self.progress_callback,
            timeout_s=self.timeout_s,
        )


class SetOperateModeAction(Action):
    """Transition the dish to OPERATE mode."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        super().__init__(
            logger,
            dish_manager_cm,
            timeout_s,
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )

        spf_command = FannedOutTangoCommand(
            logger=self.logger,
            device="SPF",
            command_name="SetOperateMode",
            device_component_manager=self.dish_manager_cm.sub_component_managers["SPF"],
            awaited_component_state={"operatingmode": SPFOperatingMode.OPERATE},
            progress_callback=self.progress_callback,
            is_device_ignored=self.dish_manager_cm.is_device_ignored("SPF"),
            skip_if_already_satisfied=True,
        )
        ds_command = FannedOutTangoLongRunningCommand(
            logger=self.logger,
            device="DS",
            command_name="SetPointMode",
            device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
            awaited_component_state={"operatingmode": DSOperatingMode.POINT},
            progress_callback=self.progress_callback,
            skip_if_already_satisfied=True,
        )

        self._handler = ActionHandler(
            self.logger,
            "SetOperateMode",
            [spf_command, ds_command],
            # use _dish_manager_cm._component_state to pass the dict by reference
            # _dish_manager_cm.component_state will use the tango base property which will do a
            # deep copy
            component_state=self.dish_manager_cm._component_state,
            awaited_component_state={"dishmode": DishMode.OPERATE},
            action_on_success=self.action_on_success,
            action_on_failure=self.action_on_failure,
            waiting_callback=self.waiting_callback,
            progress_callback=self.progress_callback,
            timeout_s=self.timeout_s,
        )

    def execute(
        self, task_abort_event, completed_response_msg: str = ""
    ) -> Tuple[ResultCode, str]:
        if self.dish_manager_cm._component_state["configuredband"] in [Band.NONE, Band.UNKNOWN]:
            self._handler._trigger_failure(
                task_abort_event,
                "No configured band: SetOperateMode execution not allowed",
            )
            return ResultCode.FAILED, "No configured band: SetOperateMode execution not allowed"

        return super().execute(task_abort_event, completed_response_msg)


class CompleteMaintenanceModeAction(Action):
    """Action for handling the transition to MAINTENANCE mode."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        super().__init__(
            logger,
            dish_manager_cm,
            timeout_s,
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )

        ds_command = FannedOutTangoCommand(
            logger=self.logger,
            device="DS",
            command_name="ReleaseAuth",
            device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
            awaited_component_state={
                "dsccmdauth": DscCmdAuthType.NO_AUTHORITY,
                "dscctrlstate": DscCtrlState.NO_AUTHORITY,
            },
            progress_callback=self.progress_callback,
        )

        self._handler = ActionHandler(
            self.logger,
            "ReleaseAuth",
            [ds_command],
            component_state=self.dish_manager_cm._component_state,
            awaited_component_state={
                "dsccmdauth": DscCmdAuthType.NO_AUTHORITY,
                "dscctrlstate": DscCtrlState.NO_AUTHORITY,
            },
            progress_callback=self.progress_callback,
            timeout_s=self.timeout_s,
        )
        # override the default success handler to complete the maintenance mode transition.
        self._handler._trigger_success = self.complete_maintenance_mode

    def complete_maintenance_mode(self, *args, **kwargs) -> Tuple[ResultCode, str]:
        component_manager = self.dish_manager_cm
        ds_component_manager = component_manager.sub_component_managers["DS"]
        if isinstance(ds_component_manager, DSComponentManager):
            if component_manager._component_state["dishmode"] != DishMode.STOW:
                self.logger.warning(
                    "Cannot transition to MAINTENANCE mode because the dish is not in STOW mode."
                )
                return ResultCode.FAILED, "Dish is not in STOW mode."
            self.logger.info("ReleaseAuth completed.")
            self.logger.debug("Transitioning from STOW to MAINTENANCE mode.")
        elif ds_component_manager._component_state["operatingmode"] != DSOperatingMode.MAINTENANCE:
            self.logger.warning(
                "Cannot complete to MAINTENANCE mode because the AP is not in maintenance mode."
            )
            return ResultCode.FAILED, "Dish is not in Maintenance mode."

        component_manager._set_maintenance_mode_active()
        component_manager._update_component_state(dishmode=DishMode.MAINTENANCE)
        final_message = "SetMaintenanceMode completed."
        self.progress_callback(progress_info=final_message)
        self.logger.info(final_message)
        return ResultCode.OK, final_message


class SetMaintenanceModeAction(Action):
    """Transition the dish to MAINTENANCE mode."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        super().__init__(
            logger,
            dish_manager_cm,
            timeout_s,
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )
        awaited_dish_mode_before_maint_completion = {}

        # The command fanout to DS on going to DishMode MAINTENANCE requires fanning out;
        # - Command Stow() if the regular SKA DS Controller is being controlled
        # - Command APMaintenance() if the MeerKAT AP is being controlled
        ds_sub_component_manager = self.dish_manager_cm.sub_component_managers["DS"]
        if isinstance(ds_sub_component_manager, DSComponentManager):
            ds_command = FannedOutTangoCommand(
                logger=self.logger,
                device="DS",
                command_name="Stow",
                device_component_manager=ds_sub_component_manager,
                awaited_component_state={"operatingmode": DSOperatingMode.STOW},
                progress_callback=self.progress_callback,
            )
            awaited_dish_mode_before_maint_completion = {"dishmode": DishMode.STOW}
        else:
            ds_command = FannedOutTangoLongRunningCommand(
                logger=self.logger,
                device="DS",
                command_name="APMaintenance",
                device_component_manager=ds_sub_component_manager,
                awaited_component_state={
                    "operatingmode": DSOperatingMode.MAINTENANCE,
                },
                progress_callback=self.progress_callback,
                timeout_s=AP_MAINTENANCE_CMD_TIMEOUT,
            )
            # Dish Mode calculation will go to UNKNOWN while DSOperatingMode is MAINTENANCE
            # therefore we dont await a particular dish Mode
            awaited_dish_mode_before_maint_completion = {}

        spfrx_command = FannedOutTangoCommand(
            logger=self.logger,
            device="SPFRX",
            command_name="SetStandbyMode",
            device_component_manager=self.dish_manager_cm.sub_component_managers["SPFRX"],
            awaited_component_state={"operatingmode": SPFRxOperatingMode.STANDBY},
            progress_callback=self.progress_callback,
            is_device_ignored=self.dish_manager_cm.is_device_ignored("SPFRX"),
        )
        spf_command = FannedOutTangoCommand(
            logger=self.logger,
            device="SPF",
            command_name="SetMaintenanceMode",
            device_component_manager=self.dish_manager_cm.sub_component_managers["SPF"],
            awaited_component_state={"operatingmode": SPFOperatingMode.MAINTENANCE},
            progress_callback=self.progress_callback,
            is_device_ignored=self.dish_manager_cm.is_device_ignored("SPF"),
        )

        complete_maintenance_transition = CompleteMaintenanceModeAction(
            logger=self.logger,
            dish_manager_cm=self.dish_manager_cm,
            timeout_s=self.timeout_s,
            progress_callback=self.progress_callback,
        )

        self._handler = ActionHandler(
            self.logger,
            "SetMaintenanceMode",
            [ds_command, spfrx_command, spf_command],
            # use _dish_manager_cm._component_state to pass the dict by reference
            # _dish_manager_cm.component_state will use the tango base property which will do a
            # deep copy
            component_state=self.dish_manager_cm._component_state,
            awaited_component_state=awaited_dish_mode_before_maint_completion,
            action_on_success=self.action_on_success or complete_maintenance_transition,
            action_on_failure=self.action_on_failure,
            waiting_callback=self.waiting_callback,
            progress_callback=self.progress_callback,
            timeout_s=self.timeout_s,
        )

    def execute(
        self, task_abort_event, completed_response_msg: str = ""
    ) -> Tuple[ResultCode, str]:
        if not self.dish_manager_cm.is_device_ignored("SPFRX"):
            # TODO: Wait for the SPFRx to implement maintenance mode
            self.logger.debug("Nothing done on SPFRx, awaiting implementation on it.")

        completed_response_msg = (
            completed_response_msg or "SetMaintenanceMode: initial actions completed."
        )
        return super().execute(task_abort_event, completed_response_msg)


class TrackAction(Action):
    """Transition the dish to Track mode."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        """:param logger: Logger instance.
        :type logger: logging.Logger
        :param dish_manager_cm: The DishManagerComponentManager instance.
        :type dish_manager_cm: DishManagerComponentManager
        :param action_on_success: Optional Action to execute automatically if this action succeeds.
        :type action_on_success: Optional[Action]
        :param action_on_failure: Optional Action to execute automatically if this action fails.
        :type action_on_failure: Optional[Action]
        :param waiting_callback: Optional callback executed periodically while waiting on commands.
        :type waiting_callback: Optional[Callable]
        :param progress_callback: Optional callback for reporting progress.
        :type progress_callback: Optional[Callable]
        """
        super().__init__(
            logger,
            dish_manager_cm,
            0,  # no timeout for the track action since there is no awaited_component_state
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )
        ds_command = FannedOutTangoLongRunningCommand(
            logger=self.logger,
            device="DS",
            command_name="Track",
            device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
            progress_callback=self.progress_callback,
        )

        self._handler = ActionHandler(
            self.logger,
            "Track",
            [ds_command],
            # use _dish_manager_cm._component_state to pass the dict by reference
            # _dish_manager_cm.component_state will use the tango base property which will do a
            # deep copy
            component_state=self.dish_manager_cm._component_state,
            action_on_success=self.action_on_success,
            action_on_failure=self.action_on_failure,
            waiting_callback=self.waiting_callback,
            progress_callback=self.progress_callback,
        )

    def execute(self, task_abort_event, completed_response_msg: str = ""):
        completed_message = (
            "Track command has been executed on DS. "
            "Monitor the achievedTargetLock attribute to determine when the dish is on source."
        )
        completed_response_msg = completed_response_msg or completed_message
        return super().execute(task_abort_event, completed_response_msg=completed_response_msg)


class TrackStopAction(Action):
    """Stop Tracking."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        super().__init__(
            logger,
            dish_manager_cm,
            timeout_s,
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )
        ds_command = FannedOutTangoLongRunningCommand(
            logger=self.logger,
            device="DS",
            command_name="TrackStop",
            device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
            awaited_component_state={"pointingstate": PointingState.READY},
            progress_callback=self.progress_callback,
        )

        self._handler = ActionHandler(
            self.logger,
            "TrackStop",
            [ds_command],
            # use _dish_manager_cm._component_state to pass the dict by reference
            # _dish_manager_cm.component_state will use the tango base property which will do a
            # deep copy
            component_state=self.dish_manager_cm._component_state,
            awaited_component_state={"pointingstate": PointingState.READY},
            action_on_success=self.action_on_success,
            action_on_failure=self.action_on_failure,
            waiting_callback=self.waiting_callback,
            progress_callback=self.progress_callback,
            timeout_s=self.timeout_s,
        )


class ConfigureBandAction(Action):
    """Configure band on DS and SPFRx."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        requested_cmd: str,
        band: Optional[Band] = None,
        synchronise: Optional[bool] = None,
        data: Optional[str] = None,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        super().__init__(
            logger,
            dish_manager_cm,
            timeout_s,
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )
        self.band = band
        self.synchronise = synchronise
        self.data = data
        # If data is provided then band and synchronise are ignored
        assert (self.data is not None) or (
            self.band is not None and self.synchronise is not None
        ), "Either data or both band and synchronise must be provided"

        self.indexer_enum = IndexerPosition(int(band)) if band is not None else None
        self.requested_cmd = requested_cmd
        b5dc_set_frequency_command = None

        if self.data is not None:
            data_json = json.loads(self.data)
            dish_data = data_json.get("dish")
            receiver_band = dish_data.get("receiver_band")
            sub_band = dish_data.get("sub_band")
            # Override band and indexer_enum if json data is provided
            self.band = Band[f"B{receiver_band}"]
            spfrx_awaited_band = self.band
            self.indexer_enum = IndexerPosition[f"B{receiver_band}"]

            if receiver_band == "5b":
                # NOTE according to ADR-102 dish lmc should send B1 to SPFRx if the receiver band
                # is B5b. SPFRx firmware v3.1.0, does not handle that mapping internally, so we
                # need to override the receiver_band in the json data to B1
                data_json["dish"]["receiver_band"] = "1"
                self.data = json.dumps(data_json)
                # await for B1 band to be configured on SPFRx if the requested band is B5b
                spfrx_awaited_band = Band.B1
                self.logger.warning("B5b receiver band mapped to B1 for SPFRx configuration")

                b5dc_manager = self.dish_manager_cm.sub_component_managers.get("B5DC")
                if not b5dc_manager:
                    self.logger.info(
                        "Monitoring and control not set up for B5DC device,"
                        " skipping frequency configuration.",
                        extra=OPERATOR_TAG,
                    )
                else:
                    sub_band_int = int(sub_band)
                    # WORKAROUND for B5DC DD versus ICD discrepancy
                    # Swap the subband 2 and 3
                    # https://jira.skatelescope.org/browse/SKB-1475
                    if sub_band_int == 2:
                        sub_band_int = 3
                    elif sub_band_int == 3:
                        sub_band_int = 2
                    self.logger.warning("Swapping sub-band 2 and 3 to resolve SKB-1475.")
                    # Remove after DD and ICD discrepancy resolved

                    b5dc_freq_enum = B5dcFrequency(sub_band_int)
                    b5dc_set_frequency_command = FannedOutTangoLongRunningCommand(
                        logger=self.logger,
                        device="B5DC",
                        command_name="SetFrequency",
                        device_component_manager=b5dc_manager,
                        command_argument=b5dc_freq_enum,
                        awaited_component_state={
                            "rfcmfrequency": b5dc_freq_enum.frequency_value_ghz()
                        },
                        progress_callback=self.progress_callback,
                        is_device_ignored=self.dish_manager_cm.is_device_ignored("B5DC"),
                    )

            spfrx_configure_band_command = FannedOutTangoCommand(
                logger=self.logger,
                device="SPFRX",
                command_name=self.requested_cmd,
                device_component_manager=self.dish_manager_cm.sub_component_managers["SPFRX"],
                command_argument=self.data,
                awaited_component_state={
                    "configuredband": spfrx_awaited_band,
                    "operatingmode": SPFRxOperatingMode.OPERATE,
                },
                progress_callback=self.progress_callback,
                is_device_ignored=self.dish_manager_cm.is_device_ignored("SPFRX"),
            )

        else:
            spfrx_awaited_band = self.band
            spfrx_requested_cmd = self.requested_cmd
            if self.band == Band.B5b:
                # send B1 to SPFRx if the requested band is B5b for the old interface
                spfrx_requested_cmd = "ConfigureBand1"
                # await for band B1 to be configured on SPFRx if the requested band is B5b
                spfrx_awaited_band = Band.B1

            spfrx_configure_band_command = FannedOutTangoCommand(
                logger=self.logger,
                device="SPFRX",
                command_name=spfrx_requested_cmd,
                device_component_manager=self.dish_manager_cm.sub_component_managers["SPFRX"],
                command_argument=self.synchronise,
                awaited_component_state={},
                progress_callback=self.progress_callback,
                is_device_ignored=self.dish_manager_cm.is_device_ignored("SPFRX"),
            )

        spfrx_wait_for_config_action = FannedOutWaitForState(
            logger=self.logger,
            device="SPFRX",
            device_component_manager=self.dish_manager_cm.sub_component_managers["SPFRX"],
            awaited_component_state={"operatingmode": SPFRxOperatingMode.CONFIGURE},
            timeout_s=SPFRX_CONFIG_WAIT_TIME,
            continue_on_timeout=True,
            progress_callback=self.progress_callback,
            is_device_ignored=self.dish_manager_cm.is_device_ignored("SPFRX"),
            wait_name="Wait for operatingMode.CONFIGURE",
        )
        spfrx_wait_for_operate_action = FannedOutWaitForState(
            logger=self.logger,
            device="SPFRX",
            device_component_manager=self.dish_manager_cm.sub_component_managers["SPFRX"],
            awaited_component_state={
                "operatingmode": SPFRxOperatingMode.OPERATE,
            },
            timeout_s=SPFRX_OPERATE_WAIT_TIME,
            continue_on_timeout=False,
            progress_callback=self.progress_callback,
            is_device_ignored=self.dish_manager_cm.is_device_ignored("SPFRX"),
            wait_name="Wait for operatingMode.OPERATE",
        )

        spfrx_wait_for_band_action = FannedOutWaitForState(
            logger=self.logger,
            device="SPFRX",
            device_component_manager=self.dish_manager_cm.sub_component_managers["SPFRX"],
            awaited_component_state={
                "configuredband": spfrx_awaited_band,
            },
            timeout_s=SPFRX_BAND_WAIT_TIME,
            continue_on_timeout=False,
            progress_callback=self.progress_callback,
            is_device_ignored=self.dish_manager_cm.is_device_ignored("SPFRX"),
            wait_name=f"Wait for configuredband {spfrx_awaited_band}",
        )

        fanned_out_commands: list[FannedOutTangoCommand | FannedOutWaitForState] = [
            spfrx_configure_band_command,
            spfrx_wait_for_config_action,
            spfrx_wait_for_operate_action,
            spfrx_wait_for_band_action,
        ]
        # Only fan out the DS SetIndexPosition command if the band is changing
        if self.dish_manager_cm._component_state["configuredband"] != self.band:
            ds_set_index_position_command = FannedOutTangoLongRunningCommand(
                logger=self.logger,
                device="DS",
                command_name="SetIndexPosition",
                device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
                command_argument=self.indexer_enum,
                awaited_component_state={"indexerposition": self.indexer_enum},
                timeout_s=INDEXER_POS_TIMEOUT,
                progress_callback=self.progress_callback,
            )
            fanned_out_commands.insert(0, ds_set_index_position_command)

        if b5dc_set_frequency_command:
            fanned_out_commands.append(b5dc_set_frequency_command)

        self._handler = SequentialActionHandler(
            logger=self.logger,
            action_name=self.requested_cmd,
            fanned_out_commands=fanned_out_commands,
            component_state=self.dish_manager_cm._component_state,
            awaited_component_state={"configuredband": self.band},
            action_on_success=action_on_success,
            action_on_failure=action_on_failure,
            waiting_callback=self.waiting_callback,
            progress_callback=self.progress_callback,
            timeout_s=self.timeout_s,
        )

    def execute(
        self, task_abort_event, completed_response_msg: str = ""
    ) -> Tuple[ResultCode, str]:
        self.logger.info(f"{self.requested_cmd} called")
        return super().execute(task_abort_event, completed_response_msg)


class ConfigureBandActionSequence(Action):
    """Sequence to set the dish power, configure a band, and then go to operate mode."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        requested_cmd: str,
        band: Optional[Band] = None,
        synchronise: Optional[bool] = None,
        data: Optional[str] = None,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        super().__init__(
            logger,
            dish_manager_cm,
            timeout_s,
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )
        self.band = band
        self.synchronise = synchronise
        self.data = data
        self.indexer_enum = IndexerPosition(int(band)) if band is not None else None
        self.requested_cmd = requested_cmd

    def execute(
        self, task_abort_event, completed_response_msg: str = ""
    ) -> Tuple[ResultCode, str]:
        """Execute the defined action."""
        current_dish_mode = self.dish_manager_cm._component_state["dishmode"]

        # Step 3: Operate mode action (final step)
        operate_action = SetOperateModeAction(
            logger=self.logger,
            dish_manager_cm=self.dish_manager_cm,
            action_on_success=self.action_on_success,
            action_on_failure=self.action_on_failure,
            waiting_callback=self.waiting_callback,
            timeout_s=self.timeout_s,
            progress_callback=self.progress_callback,
        )

        final_action = operate_action if current_dish_mode != DishMode.STOW else None

        # Step 2: Configure band action
        configure_action = ConfigureBandAction(
            logger=self.logger,
            dish_manager_cm=self.dish_manager_cm,
            band=self.band,
            synchronise=self.synchronise,
            data=self.data,
            requested_cmd=self.requested_cmd,
            action_on_success=final_action,  # chain operate action if we aren't in STOW
            waiting_callback=self.waiting_callback,
            timeout_s=self.timeout_s,
            progress_callback=self.progress_callback,
        )

        # Step 0 :apply appropriate pointing models before configuring the band
        # Case for Json arg configureband command
        if self.data:
            try:
                data_json = json.loads(self.data)
                dish_data = data_json.get("dish", {})
                band_name = dish_data.get("receiver_band")
                band_param_name = f"band{band_name}pointingmodelparams"

                result_code, msg = self.dish_manager_cm.reapply_pointing_model(
                    band_param_name, band_name
                )
                if result_code == ResultCode.FAILED:
                    return result_code, msg

            except (json.JSONDecodeError, ValueError) as err:
                self.logger.error(f"Invalid JSON: {err}", extra=OPERATOR_TAG)
                return ResultCode.FAILED, str(err)

        else:
            band_name = "Band name not set"
            # Case for Non json arg configureband commands
            if self.band in [Band.B5a, Band.B5b]:
                enum_name = self.band.name
                # Band name becomes '5a' or '5b'
                band_name = enum_name[1:]
            elif self.band:
                band_name = str(self.band.value)
            band_param_name = f"band{band_name}pointingmodelparams"

            result_code, msg = self.dish_manager_cm.reapply_pointing_model(
                band_param_name,
                band_name,
            )
            if result_code == ResultCode.FAILED:
                return result_code, msg

        # Step 1: Pre-action if we need LP -> FP
        if current_dish_mode == DishMode.STANDBY_LP:
            pre_action = SetStandbyFPModeAction(
                logger=self.logger,
                dish_manager_cm=self.dish_manager_cm,
                action_on_success=configure_action,  # chain configure action
                waiting_callback=self.waiting_callback,
                timeout_s=self.timeout_s,
                progress_callback=self.progress_callback,
            )
            return pre_action.execute(task_abort_event, completed_response_msg)
        # If no LP -> FP transition is needed then start with ConfigureBand
        return configure_action.execute(task_abort_event, completed_response_msg)


class ConfigureBand6Action(Action):
    """Configure band 6 on DS."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        self.band = Band.B6
        self.requested_cmd = "ConfigureBand6"
        super().__init__(
            logger,
            dish_manager_cm,
            timeout_s,
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback=progress_callback,
        )
        fanned_out_commands = []

        if self.dish_manager_cm._component_state["configuredband"] != self.band:
            ds_set_index_position_command = FannedOutTangoLongRunningCommand(
                logger=self.logger,
                device="DS",
                command_name="SetIndexPosition",
                device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
                command_argument=7,
                awaited_component_state={"indexerposition": IndexerPosition.B6},
                timeout_s=INDEXER_POS_TIMEOUT,
                progress_callback=self.progress_callback,
            )
            fanned_out_commands.insert(0, ds_set_index_position_command)

        self._handler = ActionHandler(
            logger=self.logger,
            action_name=self.requested_cmd,
            fanned_out_commands=fanned_out_commands,
            component_state=self.dish_manager_cm._component_state,
            awaited_component_state={"configuredband": self.band},
            action_on_success=action_on_success,
            action_on_failure=action_on_failure,
            waiting_callback=self.waiting_callback,
            progress_callback=self.progress_callback,
            timeout_s=self.timeout_s,
        )

    def execute(
        self, task_abort_event, completed_response_msg: str = ""
    ) -> Tuple[ResultCode, str]:
        self.logger.info(f"{self.requested_cmd} called")
        return super().execute(task_abort_event, completed_response_msg)


class SlewAction(Action):
    """Slew the dish to the specified target coordinates."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        target: list[float],
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        """:param logger: Logger instance.
        :type logger: logging.Logger
        :param dish_manager_cm: The DishManagerComponentManager instance.
        :type dish_manager_cm: DishManagerComponentManager
        :target: The target coordinates to slew to.
        :type target: list[float]
        :param action_on_success: Optional Action to execute automatically if this action succeeds.
        :type action_on_success: Optional[Action]
        :param action_on_failure: Optional Action to execute automatically if this action fails.
        :type action_on_failure: Optional[Action]
        :param waiting_callback: Optional callback executed periodically while waiting on commands.
        :type waiting_callback: Optional[Callable]
        :param progress_callback: Optional callback to report progress.
        :type progress_callback: Optional[Callable]
        """
        super().__init__(
            logger,
            dish_manager_cm,
            0,  # no timeout for the slew action since there is no awaited_component_state
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )
        self.completed_message = (
            f"The DS has been commanded to Slew to {target}. "
            "Monitor the pointing attributes for the completion status of the task."
        )

        ds_command = FannedOutTangoLongRunningCommand(
            logger=self.logger,
            device="DS",
            command_name="Slew",
            device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
            command_argument=target,
            progress_callback=self.progress_callback,
        )

        self._handler = ActionHandler(
            logger=self.logger,
            action_name="Slew",
            fanned_out_commands=[ds_command],
            component_state=self.dish_manager_cm._component_state,
            action_on_success=action_on_success,
            action_on_failure=action_on_failure,
            waiting_callback=self.waiting_callback,
            progress_callback=self.progress_callback,
        )

    def execute(
        self, task_abort_event, completed_response_msg: str = ""
    ) -> Tuple[ResultCode, str]:
        completed_response_msg = completed_response_msg or self.completed_message
        return super().execute(task_abort_event, completed_response_msg=completed_response_msg)


class TrackLoadStaticOffAction(Action):
    """TrackLoadStaticOff action."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        off_xel,
        off_el,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        super().__init__(
            logger,
            dish_manager_cm,
            timeout_s,
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )

        ds_command = FannedOutTangoLongRunningCommand(
            logger=self.logger,
            device="DS",
            command_name="TrackLoadStaticOff",
            device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
            command_argument=[off_xel, off_el],
            awaited_component_state={
                "actstaticoffsetvaluexel": off_xel,
                "actstaticoffsetvalueel": off_el,
            },
            progress_callback=self.progress_callback,
        )

        self._handler = ActionHandler(
            logger=self.logger,
            action_name="TrackLoadStaticOff",
            fanned_out_commands=[ds_command],
            component_state=self.dish_manager_cm._component_state,
            awaited_component_state={
                "actstaticoffsetvaluexel": off_xel,
                "actstaticoffsetvalueel": off_el,
            },
            action_on_success=action_on_success,
            action_on_failure=action_on_failure,
            waiting_callback=self.waiting_callback,
            progress_callback=self.progress_callback,
            timeout_s=self.timeout_s,
        )


class InterlockAckAction(Action):
    """Acknowledge Interlock on DSC."""

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        super().__init__(
            logger,
            dish_manager_cm,
            timeout_s,
            action_on_success,
            action_on_failure,
            waiting_callback,
            progress_callback,
        )
        ds_command = FannedOutTangoLongRunningCommand(
            logger=self.logger,
            device="DS",
            command_name="InterLockAck",
            device_component_manager=self.dish_manager_cm.sub_component_managers["DS"],
            awaited_component_state={},
            progress_callback=self.progress_callback,
        )

        self._handler = ActionHandler(
            self.logger,
            "InterLockAck",
            [ds_command],
            # use _dish_manager_cm._component_state to pass the dict by reference
            # _dish_manager_cm.component_state will use the tango base property which will do a
            # deep copy
            component_state=self.dish_manager_cm._component_state,
            awaited_component_state={},
            action_on_success=self.action_on_success,
            action_on_failure=self.action_on_failure,
            waiting_callback=self.waiting_callback,
            progress_callback=self.progress_callback,
            timeout_s=self.timeout_s,
        )
