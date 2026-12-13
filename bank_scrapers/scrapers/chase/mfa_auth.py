"""
Custom classes used in the module
"""

from typing import TypedDict, Union, NotRequired


class ChaseMfaAuth(TypedDict):
    otp_contact_option: Union[int, str]
    otp_contact_option_alternate: int
    otp_code_location: str
    # CAAS text-number picker: 1-based index of the number to text when >1
    # eligible. Numbers can mask to the same last-4; only one forwards SMS to
    # otp_code_location. Optional; defaults to 1.
    otp_text_contact_option: NotRequired[int]
