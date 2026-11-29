"""Protocol fixes for ib_async, installed when ``tastyagent.ibkr`` is imported.

ib_async 2.1.0 treats every code outside its short warning list that arrives on
an order's id as a rejection and sets the trade to Cancelled. For the codes below
IB is in fact still working the order. Believing that Cancelled, the entry walk
prices a second order next to the live one, reconciliation retires the order's
intent (for a take-profit it also clears the lot's TP, so the audit attaches a
second one), and a roll can send its close although the take-profit just filled.

A contractDetails packet that arrives after its request ended (timed out or
failed) is dropped: ib_async would raise KeyError in the socket reader.

The decoder looks these wrapper methods up on every message, so patching the
class also covers IB sessions created before the patch.
"""

from __future__ import annotations

import logging
import re

from ib_async.objects import TradeLogEntry
from ib_async.wrapper import Wrapper

logger = logging.getLogger(__name__)

# Informational notices IB attaches to a live order's id.
#   10349: "Order TIF was set to DAY based on order preset"
BENIGN_ORDER_NOTICE_CODES = frozenset({10349})

# Answers to a cancel request that IB refused: the cancel did not happen, the
# order is not gone.
#   10148: "OrderId N that needs to be cancelled cannot be cancelled, state: <state>."
#     161: "Cancel attempted when order is not in a cancellable state."
CANCEL_REJECT_CODES = frozenset({10148, 161})
_REPORTS_CANCELLED = re.compile(r"state:\s*(Api)?Cancell?ed", re.IGNORECASE)

_PATCH_MARKER = "_tastyagent_patches_applied"


def keeps_order_status(error_code: int, error_string: str) -> bool:
    """True when this message must not change the status of the order it names."""
    if error_code in BENIGN_ORDER_NOTICE_CODES:
        return True
    if error_code in CANCEL_REJECT_CODES:
        # Only an explicit "state: Cancelled" confirms that the order is gone.
        return _REPORTS_CANCELLED.search(error_string or "") is None
    return False


def apply_ib_async_patches() -> None:
    """Install the patches once per process."""
    if getattr(Wrapper, _PATCH_MARKER, False):
        return
    original_error = Wrapper.error
    original_contract_details = Wrapper.contractDetails

    def error(self, reqId, errorCode, errorString, advancedOrderRejectJson=""):
        # Only the codes above reach into ib_async's state; everything else (real
        # rejections such as 201, the 202 cancel confirmation) goes through unchanged.
        trade = None
        if reqId != -1 and keeps_order_status(errorCode, errorString):
            trade = self.trades.get((self.clientId, reqId))
        if trade is None:
            return original_error(
                self, reqId, errorCode, errorString, advancedOrderRejectJson
            )
        # Record the message on the order and pass it on; IB's own orderStatus
        # reports what happens to the order next.
        status = trade.orderStatus.status
        message = f"Notice {errorCode}: {errorString}"
        trade.log.append(TradeLogEntry(self.lastTime, status, message, errorCode))
        level = (
            logging.INFO if errorCode in BENIGN_ORDER_NOTICE_CODES else logging.WARNING
        )
        logger.log(level, "IB order %s: %s (status stays %s)", reqId, message, status)
        contract = self._reqId2Contract.get(reqId)
        self.ib.errorEvent.emit(reqId, errorCode, errorString, contract)
        return None

    def contractDetails(self, reqId, contractDetails):
        if reqId not in self._results:
            return None
        return original_contract_details(self, reqId, contractDetails)

    Wrapper.error = error
    Wrapper.contractDetails = contractDetails
    Wrapper.bondContractDetails = contractDetails
    setattr(Wrapper, _PATCH_MARKER, True)
