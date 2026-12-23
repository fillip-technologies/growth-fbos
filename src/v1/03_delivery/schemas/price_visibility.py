"""
Whether the caller of this request may see a project's agreed price and GST %.

Set once per request by `dependencies.show_agreed_price` (from the caller's permissions) and read when
a project response is turned into JSON. Anything that never set it, such as a background job or an
event built from a project, hides the price: the safe answer is the default.
"""
from contextvars import ContextVar

price_visible: ContextVar[bool] = ContextVar("agreed_price_visible", default=False)
