"""
This file provides the get_accounts_info() function for Chase (https://www.chase.com)

Example Usage:
```
tables = get_accounts_info(username="{username}", password="{password}")
for t in tables:
    print(t.to_string())
```
"""

# Standard Library Imports
from typing import List, Tuple, Dict, Union
from datetime import datetime
import re
from time import sleep

# Non-standard Library Imports
import pandas as pd
from patchright.async_api import (
    async_playwright,
    Playwright,
    Page,
    Locator,
    expect,
    FrameLocator,
    TimeoutError as PlaywrightTimeoutError,
    BrowserContext,
)
from pyvirtualdisplay import Display

# Local Imports
from bank_scrapers import ROOT_DIR
from bank_scrapers.common.log import log
from bank_scrapers.common.types import PrometheusMetric
from bank_scrapers.common.functions import convert_to_prometheus, search_files_for_int
from bank_scrapers.scrapers.common.functions import screenshot_on_timeout
from bank_scrapers.scrapers.chase.mfa_auth import ChaseMfaAuth

# Institution info
INSTITUTION: str = "Chase"
SYMBOL: str = "USD"

# Logon page
HOMEPAGE: str = "https://secure.chase.com/web/auth/dashboard#/dashboard/index/index"

# Login field selectors. Chase serves two logon variants; only one ID present
# at a time. Comma selector inside iframe, not `.or_()` (patchright frame-scope
# bug).
USERNAME_SELECTOR: str = "#userId-input, #userId-input-field-input"
PASSWORD_SELECTOR: str = "#password-input, #password-input-field-input"

# Login-form wait + reload-retry. logonbox = module-federation microapp;
# under burst load sometimes hangs on loading spinner, never mounts form
# (~1/4 back-to-back loads from exporter host; reload clears it).
LOGIN_FORM_TIMEOUT: int = 20 * 1000
LOGIN_FORM_ATTEMPTS: int = 3

# Timeout
TIMEOUT: int = 60 * 1000

# Error screenshot config
ERROR_DIR: str = f"{ROOT_DIR}/errors"

# MFA page detection. CAAS redesign (~2026-12) renders the MFA flow INSIDE the
# #logonbox iframe (same-origin), not the top document. Headings use a
# typographic apostrophe (U+2019) in "Let's make sure it's you" / "We don't
# recognize this device", so match apostrophe-free fragments.
MFA_PRIMARY_TEXT: re.Pattern = re.compile(r"make sure it")
MFA_ALTERNATE_TEXT: re.Pattern = re.compile(r"recognize this device")
MFA_TEXT: re.Pattern = re.compile(r"(make sure it|recognize this device)")


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def logon(
    page: Page, username: str, password: str, homepage: str = HOMEPAGE
) -> None:
    """
    Opens and signs on to an account
    :param page: The browser application
    :param username: Your username for logging in
    :param password: Your password for logging in
    :param homepage: The logon url to initially navigate
    """
    # Logon Page
    log.info(f"Accessing: {homepage}")
    await page.goto(homepage, timeout=TIMEOUT, wait_until="load")

    # Navigate the login iframe. logonbox microapp sometimes hangs on spinner
    # under burst load and never mounts form; wait for username field and
    # reload-retry so transient spinner-hang not fail whole run.
    log.info(f"Switching to iframe...")
    iframe: FrameLocator = page.frame_locator("#logonbox")
    username_input: Locator = iframe.locator(USERNAME_SELECTOR).first

    log.info(f"Waiting for login form...")
    for attempt in range(LOGIN_FORM_ATTEMPTS):
        try:
            await username_input.wait_for(state="visible", timeout=LOGIN_FORM_TIMEOUT)
            break
        except PlaywrightTimeoutError:
            if attempt == LOGIN_FORM_ATTEMPTS - 1:
                raise
            log.warning(
                f"Login form not visible after {LOGIN_FORM_TIMEOUT}ms "
                f"(attempt {attempt + 1}/{LOGIN_FORM_ATTEMPTS}); reloading"
            )
            await page.reload(timeout=TIMEOUT, wait_until="load")
            iframe = page.frame_locator("#logonbox")
            username_input = iframe.locator(USERNAME_SELECTOR).first

    log.info(f"Sending info to username element...")
    log.debug(f"Username: {username}")
    await username_input.press_sequentially(username, delay=100)

    # Password — same iframe scope as username.
    log.info(f"Finding password element...")
    password_input: Locator = iframe.locator(PASSWORD_SELECTOR).first

    log.info(f"Sending info to password element...")
    await password_input.press_sequentially(password, delay=100)

    # Submit
    log.info(f"Finding submit button element...")
    submit_button: Locator = iframe.locator("#signin-button")

    log.info(f"Clicking submit button element...")
    await submit_button.click(force=True)

    # Post-submit the CAAS MFA app renders inside the #logonbox iframe (same-origin
    # child frame), not the top document, so match its heading there. expect()
    # raises AssertionError on timeout (NOT PlaywrightTimeoutError), so the no-MFA
    # fallback must catch that.
    try:
        await expect(iframe.get_by_text(MFA_TEXT)).to_be_visible(timeout=TIMEOUT)
    except AssertionError:
        await expect(page).to_have_url(re.compile("^.*/overview$"), timeout=TIMEOUT)


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def wait_for_redirect(page: Page) -> None:
    """
    Wait for the page to redirect to the next stage of the login process
    :param page: The browser application
    """
    log.info("Waiting for auth page...")

    # CAAS MFA renders inside the #logonbox iframe.
    iframe: FrameLocator = page.frame_locator("#logonbox")
    await expect(iframe.get_by_text(MFA_TEXT)).to_be_visible(timeout=TIMEOUT)


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def is_mfa_redirect(page: Page) -> bool:
    """
    Checks and determines if the site is forcing MFA on the login attempt
    :param page: The browser application
    :return: True if MFA is being enforced
    """
    iframe: FrameLocator = page.frame_locator("#logonbox")
    return await iframe.get_by_text(MFA_PRIMARY_TEXT).is_visible()


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def is_mfa_redirect_alternate(page: Page) -> bool:
    """
    Checks and determines if the site is forcing MFA on the login attempt
    :param page: The browser application
    :return: True if MFA is being enforced
    """
    iframe: FrameLocator = page.frame_locator("#logonbox")
    return await iframe.get_by_text(MFA_ALTERNATE_TEXT).is_visible()


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def handle_mfa_redirect(page: Page, mfa_auth: ChaseMfaAuth = None) -> None:
    """
    Navigates the MFA workflow for this website
    Note that this function only covers Email Me options for now.
    :param page: The Chrome page/browser used for this function
    :param mfa_auth: A typed dict containing an int representation of the MFA contact opt. and a dir containing the OTP
    """
    log.info("Redirected to multi-factor authentication page.")

    # CAAS MFA renders inside the #logonbox iframe. Headings are light DOM there;
    # the option tiles/buttons are mds-* open shadow roots (Playwright pierces).
    iframe: FrameLocator = page.frame_locator("#logonbox")

    # Only automatable option is SMS; "Call us..." is voice. The clickable is the
    # list item's <a class="list-item__navigational" aria-label="Get a text ..."> —
    # match by link role/name. (get_by_text grabs the hidden accessible-text span
    # underneath, which the <a> overlays and intercepts the click.)
    log.info("Selecting text (SMS) contact option...")
    get_text_option: Locator = iframe.get_by_role(
        "link", name=re.compile(r"Get a text")
    ).first
    await expect(get_text_option).to_be_visible(timeout=TIMEOUT)
    await get_text_option.click()

    # After "Get a text", Chase either shows a number-picker (textsend page) when
    # more than one number is eligible, or sends straight to the code-entry page
    # for a single number. Wait for whichever renders (poll; patchright .or_() is
    # unreliable in frame scope).
    otp_first_input: Locator = iframe.locator("input[id='otp-input-1']")
    number_picker: Locator = iframe.locator(
        "mds-fieldset[id='eligibleTextContacts-fieldset']"
    )
    log.info("Waiting for number picker or code-entry page...")
    for _ in range(int(TIMEOUT / 500)):
        if await otp_first_input.is_visible() or await number_picker.is_visible():
            break
        await page.wait_for_timeout(500)

    # Number-picker branch (shown when >1 eligible number; single-number sessions
    # skip straight to code entry). Numbers can mask to the same last-4 but only
    # one forwards SMS to otp_code_location, so select by configured 1-based index
    # (otp_text_contact_option, default 1). Radios are native inputs (hidden under
    # mds styling), so force-click.
    if await number_picker.is_visible():
        number_index: int = 1
        if mfa_auth is not None:
            number_index = int(mfa_auth.get("otp_text_contact_option", 1))
        log.info(f"Number picker shown; selecting number #{number_index}...")
        radios: List[Locator] = await number_picker.get_by_role("radio").all()
        if radios:
            selected: Locator = radios[min(number_index, len(radios)) - 1]
            await selected.click(force=True, timeout=CLICK_ATTEMPT_TIMEOUT)
        picker_next: Locator = iframe.locator(
            "mds-button[id='nextButton']"
        ).locator("button")
        await picker_next.click(force=True)
        await expect(otp_first_input).to_be_visible(timeout=TIMEOUT)

    # Code-entry page: eight split digit boxes (#otp-input-1..8), light DOM.
    log.info("Finding OTP input box elements...")
    otp_inputs: List[Locator] = await iframe.locator("input.otp-input").all()

    # Prompt user for OTP code / read it from the configured location
    if mfa_auth is None:
        log.info("No automation info provided. Prompting user for OTP.")
        otp_code: str = input("Enter OTP Code: ")
    else:
        log.info(
            f"OTP file location found in automation info: {mfa_auth["otp_code_location"]}"
        )
        otp_code: str = search_files_for_int(
            mfa_auth["otp_code_location"], INSTITUTION, 6, 10, TIMEOUT, reverse=True
        )

    # One digit per box. press_sequentially focuses each box first, so works
    # whether or not the component auto-advances focus.
    log.info("Sending OTP digits to input box elements...")
    for i, digit in enumerate(otp_code):
        if i >= len(otp_inputs):
            break
        await otp_inputs[i].press_sequentially(digit, delay=100)

    # Submit
    log.info("Finding submit button element...")
    submit_button: Locator = iframe.locator("mds-button[id='nextButton']").locator(
        "button"
    )

    log.info("Clicking submit button element...")
    await submit_button.click(force=True)

    # OTP accepted -> CAAS hands off to dashboard; wait for code page to detach.
    # Tolerate an unexpected interstitial rather than hard-fail (run() retries).
    try:
        await otp_first_input.wait_for(state="detached", timeout=TIMEOUT)
    except PlaywrightTimeoutError:
        log.info("Code-entry page did not detach within timeout; continuing.")


# "Confirm contact information" prompt; copy seen as both "look over" and "review".
CONTACT_INFORMATION_PROMPT_PATTERN: re.Pattern = re.compile(
    r"Please (look over|review) your primary contact information"
)


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def is_contact_information_prompt(page: Page) -> bool:
    """
    Checks and determines if the site is asking to confirm primary contact information
    :param page: The browser application
    :return: True if MFA is being enforced
    """
    return await page.get_by_text(CONTACT_INFORMATION_PROMPT_PATTERN).is_visible()


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def handle_contact_information_prompt(page: Page) -> None:
    """
    Dismiss Chase's "review your primary contact information" modal
    :param page: The browser application
    """

    log.info("Dismissing primary contact information prompt...")
    # mds-dialog-modal:visible misses this modal live (custom-element host has no
    # visible box), so handle_dialog_modal cannot catch it; detect by text (as
    # is_contact_information_prompt / run() do) and click "Ask me later" by role,
    # text fallback, then Escape.
    button: Locator = page.get_by_role("button", name=DIALOG_DISMISS_PATTERN).first
    if await button.count() == 0:
        button = page.get_by_text(re.compile(r"Ask me later", re.IGNORECASE)).first
    try:
        if await button.count() > 0:
            await button.click(force=True, timeout=CLICK_ATTEMPT_TIMEOUT)
            return
        log.info("No dismiss button resolved; pressing Escape...")
        await page.keyboard.press("Escape")
    except PlaywrightTimeoutError:
        log.info("Dismiss click did not take; pressing Escape...")
        await page.keyboard.press("Escape")


# The Update Income interstitial is a role="main" full-page takeover
# (not a dialog) that Chase mounts asynchronously after the dashboard
# renders. Match on its form testid rather than body text — the copy
# changes but the testid is stable.
UPDATE_INCOME_SELECTOR: str = "form[data-testid='update-income']"


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def is_update_income_prompt(page: Page) -> bool:
    """
    Checks for Chase's "Update Income" interstitial modal that occasionally
    appears on the dashboard after login.
    :param page: The browser application
    :return: True if the prompt is shown
    """
    return await page.locator(UPDATE_INCOME_SELECTOR).is_visible()


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def handle_update_income_prompt(page: Page) -> bool:
    """
    Dismiss the Update Income interstitial if it is present.

    The interstitial replaces the dashboard React tree, so leaving it up
    detaches whatever element we're trying to click next. We click its
    Cancel button (a normal, enabled button despite the focus-lock wrapper)
    and wait for the interstitial to unmount; if Cancel doesn't take, we fall
    back to a clean re-navigation to the dashboard.

    :param page: The browser application
    :return: True if an interstitial was found and dismissed, else False
    """
    interstitial: Locator = page.locator(UPDATE_INCOME_SELECTOR)
    if not await interstitial.is_visible():
        return False

    log.info("Update Income interstitial present; clicking Cancel to dismiss...")
    try:
        cancel_button: Locator = page.locator("button[data-testid='cancel-btn']")
        await cancel_button.click(force=True, timeout=TIMEOUT)
        await interstitial.wait_for(state="hidden", timeout=TIMEOUT)
    except PlaywrightTimeoutError:
        log.info(
            "Cancel did not dismiss the interstitial; re-navigating to dashboard..."
        )
        await page.goto(HOMEPAGE, timeout=TIMEOUT, wait_until="load")
    return True


# MDS dialog modals over dashboard after render, mostly contact-information prompt
# (class `mds-dialog--cmb`, lists email/phone). React tree stays intact, unlike Update
# Income, but backdrop intercepts pointer events; clicks under it spin until timeout.
DIALOG_MODAL_SELECTOR: str = "mds-dialog-modal:visible"
DIALOG_DISMISS_PATTERN: re.Pattern = re.compile(
    r"^\s*(Ask me later|Not now|Not right now|Maybe later|Remind me later|"
    r"No thanks|Skip|Stay signed in|Close|Dismiss)\s*$",
    re.IGNORECASE,
)


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def is_dialog_modal(page: Page) -> bool:
    """
    Checks whether an MDS dialog modal is currently open over the page
    :param page: The browser application
    :return: True if a modal is visible
    """
    return await page.locator(DIALOG_MODAL_SELECTOR).count() > 0


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def handle_dialog_modal(page: Page) -> bool:
    """
    Dismiss open MDS dialog modal (e.g. contact information prompt): modal's own
    "later"/"close" button, else Escape, else re-navigate to dashboard.

    :param page: The browser application
    :return: True if a modal was found and dismissed, else False
    """
    modal: Locator = page.locator(DIALOG_MODAL_SELECTOR).first
    if await modal.count() == 0:
        return False

    log.info("Dialog modal present; dismissing...")
    try:
        dismiss_button: Locator = modal.get_by_role(
            "button", name=DIALOG_DISMISS_PATTERN
        ).first
        if await dismiss_button.count() == 0:
            dismiss_button = modal.get_by_text(DIALOG_DISMISS_PATTERN).first

        if await dismiss_button.count() > 0:
            log.info("Clicking modal dismiss button...")
            await dismiss_button.click(force=True, timeout=TIMEOUT)
        else:
            log.info("No dismiss button found in modal; pressing Escape...")
            await page.keyboard.press("Escape")
        await modal.wait_for(state="hidden", timeout=TIMEOUT)
    except PlaywrightTimeoutError:
        log.info("Modal did not close; re-navigating to dashboard...")
        await page.goto(HOMEPAGE, timeout=TIMEOUT, wait_until="load")
    return True


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def handle_mfa_redirect_alternate(
    page: Page, password: str, mfa_auth: ChaseMfaAuth = None
) -> None:
    """
    Navigates the MFA workflow for this website
    Note that this function only covers Email Me options for now.
    :param page: The Chrome page/browser used for this function
    :param password: User's password to enter along with OTP
    :param mfa_auth: A typed dict containing an int representation of the MFA contact opt. and a dir containing the OTP
    """
    log.info(f"Redirected to traditional multi-factor authentication page.")

    # Wait for the expand option to become clickable or else can lead to bugs where the list doesn't expand correctly
    log.info(
        f"Finding list expand button element and waiting for it to be clickable..."
    )
    expand_button: Locator = page.locator(
        "div[id='simplerAuth-dropdownoptions-styledselect']"
    )

    # Then click it
    log.info(f"Clicking list expand button element...")
    await expand_button.click()

    dropdown_locator: Locator = page.locator(
        "ul[id='ul-list-container-simplerAuth-dropdownoptions-styledselect']"
    )

    # Identify MFA options
    log.info(f"Waiting for contact options elements to be visible...")
    contact_options_locator: Locator = dropdown_locator.locator(
        "a.option:not([aria-disabled]):not([rel='Call'])"
    )

    # Click again if necessary
    while not await contact_options_locator.first.is_visible():
        await expand_button.click()

    await expect(contact_options_locator.first).to_be_visible(timeout=TIMEOUT)
    log.info("Getting contact options from dropdown...")
    contact_options_locators: List[Locator] = await contact_options_locator.all()
    contact_options: List[Tuple[Locator, str]] = list()
    for contact_option in contact_options_locators:
        contact_option_label_locator: Locator = contact_option.locator(
            "xpath=preceding::a[contains(@class, 'groupLabelContainer')][1]"
        )
        contact_option_text: str = await contact_option.text_content()
        contact_option_text: str = contact_option_text.strip()

        contact_option_label_text: str = (
            await contact_option_label_locator.text_content()
        )
        contact_option_label_text: str = contact_option_label_text.strip()

        contact_options.append(
            (contact_option, f"{contact_option_label_text}: {contact_option_text}")
        )

    # Prompt user input for MFA option
    if mfa_auth is None:
        log.info(f"No automation info provided. Prompting user for contact option.")
        for i, l in enumerate(contact_options):
            print(f"{i + 1}: {l[1]}")
        option: str = input("Please select one: ")
    else:
        log.info(f"Contact option found in automation info.")
        option: str = str(mfa_auth["otp_contact_option_alternate"])
    option_index: int = int(option) - 1
    log.debug(f"Contact option: {option_index}")

    # Click based on user input
    async def click_contact_option(contact_option, expand_button, n=0):
        # Click again if necessary
        if not await contact_option.is_visible():
            log.info(f"Clicking list expand button element...")
            await expand_button.click()

        if not await contact_option.is_visible():
            log.info(f"Contact option not visible. Trying again...")
            await click_contact_option(contact_option, expand_button, n + 1)

        log.info(f"Clicking element for user selected contact option...")
        await contact_option.click()

    n = 0
    while await page.get_by_text("Choose one").is_visible() and n * 1000 < TIMEOUT:
        log.info(f"Attempting to select contact option from dropdown...")
        n += 1
        if n * 1000 >= TIMEOUT:
            raise TimeoutError("Timeout while selecting contact option")
        await click_contact_option(contact_options[option_index][0], expand_button)
        sleep(1)

    # Click submit once it becomes clickable
    log.info(f"Finding submit button element and waiting for it to be clickable...")
    next_button: Locator = page.locator("button[id='requestIdentificationCode-sm']")

    log.info(f"Clicking submit button element...")
    await next_button.click()

    # Prompt user for OTP code and enter onto the page
    log.info(f"Finding input box element for OTP...")
    otp_input: Locator = page.locator("input[id='otpcode_input-input-field']")

    # Prompt user input for MFA option
    if mfa_auth is None:
        log.info(f"No automation info provided. Prompting user for OTP.")
        otp_code: str = input("Enter OTP Code: ")
    else:
        log.info(
            f"OTP file location found in automation info: {mfa_auth["otp_code_location"]}"
        )
        otp_code: str = search_files_for_int(
            mfa_auth["otp_code_location"], INSTITUTION, 6, 10, TIMEOUT, reverse=True
        )

    log.info(f"Sending info to OTP input box element...")
    await otp_input.press_sequentially(otp_code, delay=100)

    # Re-enter the password on the OTP page
    log.info(f"Finding password element...")
    password_input: Locator = page.locator("input[id='password_input-input-field']")

    log.info(f"Sending info to password element...")
    await password_input.press_sequentially(password, delay=100)

    # Click submit once it becomes clickable
    log.info(f"Finding submit button element...")
    submit_button: Locator = page.locator("button[id='log_on_to_landing_page-sm']")

    log.info(f"Clicking submit button element...")
    async with page.expect_navigation(
        url=re.compile(r"/dashboard/"), wait_until="load", timeout=TIMEOUT
    ):
        await submit_button.click()


# Per-attempt click timeout. Short so one overlay-blocked click can't eat the whole
# budget; seek_accounts_data retries. Overlays that intercept the dashboard click:
# Update Income (div form), contact-info mds-dialog-modal, and the demographicsSpinner
# loading interstitial (div#interstitial), which has nothing to dismiss and clears
# itself.
CLICK_ATTEMPT_TIMEOUT: int = 10 * 1000
OVERLAY_SETTLE: int = 3 * 1000
SEEK_ATTEMPTS: int = 5


async def click_through_interstitial(page: Page, target: Locator) -> bool:
    """
    Click `target` with a short timeout. If an overlay intercepts it, the click
    times out; dismiss the known overlays (Update Income, dialog modal) and tell the
    caller to retry the whole sequence. A blocked click with nothing to dismiss is
    the demographicsSpinner loading interstitial, so wait briefly for it to clear.

    A single blocked click must not be terminal: previously the click ran for the
    full TIMEOUT and raised, so seek_accounts_data never got to retry.

    :param page: The browser application
    :param target: The element to click
    :return: True if the click landed, False if blocked (overlays cleared) and the
        caller should retry
    """
    try:
        await target.click(timeout=CLICK_ATTEMPT_TIMEOUT)
        return True
    except PlaywrightTimeoutError:
        dismissed: bool = await handle_update_income_prompt(page)
        dismissed = await handle_dialog_modal(page) or dismissed
        # mds-dialog-modal:visible misses the live contact-info modal, so detect it
        # by text (same check run() uses) and dismiss it.
        if not dismissed and await is_contact_information_prompt(page):
            await handle_contact_information_prompt(page)
            dismissed = True
        if not dismissed:
            log.info(
                "Click blocked but no overlay to dismiss; waiting for loading "
                "overlay to clear..."
            )
            await page.wait_for_timeout(OVERLAY_SETTLE)
        return False


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def seek_accounts_data(page: Page) -> None:
    """
    Navigate the website and click download button for the accounts data
    :param page: The Chrome browser application
    """
    # Update Income interstitial or dialog modal can appear before or mid-navigation,
    # detaching or covering clicked element. Guard every click; retry whole "More" then
    # "Account details" sequence, since dismissing overlay closes dropdown.
    dropdown_shadow_root: Locator = page.locator("mds-button[text='More']")
    # MDS now renders the menu-item buttons in the component's shadow tree even
    # when collapsed, so a bare `button` matches 10 (trigger + items) and the
    # strict-mode click fails. Scope to the trigger: only it has aria-haspopup.
    dropdown: Locator = dropdown_shadow_root.locator("button[aria-haspopup='menu']")
    account_details_button: Locator = dropdown_shadow_root.locator(
        "mds-menu-button-overlay"
    ).locator("button[aria-label='Account details']")

    for attempt in range(SEEK_ATTEMPTS):
        # Clear interstitial or modal already on dashboard first.
        await handle_update_income_prompt(page)
        await handle_dialog_modal(page)

        log.info("Clicking accounts dropdown element...")
        if not await click_through_interstitial(page, dropdown):
            continue

        log.info("Clicking button for account details element...")
        if not await click_through_interstitial(page, account_details_button):
            continue

        return

    raise PlaywrightTimeoutError(
        "Could not reach account details: a dashboard overlay (Update Income, "
        f"contact-info modal or loading spinner) kept intercepting the click after "
        f"{SEEK_ATTEMPTS} attempts."
    )


# Account details page, 2026-09 redesign. Old `h2.accountdetails` / `dl.details-bar`
# markup gone; now title heading plus sections, each heading span plus label/value
# "tiles". Match BEM classes and testids; hashed utility classes rotate.
ACCOUNT_TITLE_SELECTOR: str = "[data-testid='account-details-header-title']"
DETAILS_SECTION_SELECTOR: str = (
    "div.account-details__content > div"
    ":has([data-testid='details-section-title-text'])"
)
DETAILS_SECTION_TITLE_SELECTOR: str = "[data-testid='details-section-title-text']"
DETAILS_TILE_SELECTOR: str = "div.account-details__tileItem"
DETAILS_LABEL_SELECTOR: str = "[data-testid='details-label-wrapper']"


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def get_account_number(page: Page) -> str:
    """
    Gets the account number from the credit card details page
    :param page: The browser application
    :return: A string containing the account number
    """
    log.info(f"Finding account number element...")
    # Diagnostic: header selector timed out and Chase signed out during the 60s wait
    # (saved page was the logged-out homepage), so log the account-details page's
    # heading candidates here, before the wait, to see if the testid was renamed.
    try:
        headings: List[str] = await page.evaluate(
            "() => { const o=[]; const w=r=>{ "
            "r.querySelectorAll('[data-testid],[role=heading],h1,h2').forEach(e=>{ "
            "const tid=e.getAttribute('data-testid')||''; "
            "const tx=(e.textContent||'').trim().slice(0,45); "
            "if(tid.includes('header')||tid.includes('title')"
            "||e.getAttribute('role')==='heading'||/^H[12]$/.test(e.tagName)) "
            "o.push((tid?('testid='+tid):e.tagName)+': '+tx); }); "
            "r.querySelectorAll('*').forEach(e=>{if(e.shadowRoot)w(e.shadowRoot)}); }; "
            "w(document); return o.slice(0,25); }"
        )
        log.info(f"[diag] chase account-details url: {page.url}")
        log.info(f"[diag] chase heading candidates: {headings}")
    except Exception as exc:  # noqa: BLE001 - diagnostic only
        log.info(f"[diag] chase heading enumeration failed: {exc}")
    account_number_element: Locator = page.locator(ACCOUNT_TITLE_SELECTOR)
    account_number_text: str = await account_number_element.text_content(
        timeout=TIMEOUT
    )

    # Heading e.g. "Sapphire Preferred (...2891)"; take masked number in parentheses
    # so digits in card name can't leak in.
    log.debug(f"Account number (raw): {account_number_text}")
    masked: re.Match = re.search(r"\(\.*\s*(\d+)\)", account_number_text)
    account_number: str = (
        masked.group(1) if masked else re.sub("[^0-9]", "", account_number_text)
    )

    return account_number


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def get_detail_tables(page: Page) -> List[Locator]:
    """
    Gets the web elements for the sections containing the account details
    (Account Information, Recent payment activity, ...) on the details page
    :param page: The browser application
    :return: A list containing the web elements for the sections
    """
    log.info(f"Finding account details elements...")

    sections: Locator = page.locator(DETAILS_SECTION_SELECTOR)
    await sections.first.wait_for(state="visible", timeout=TIMEOUT)

    tables: List[Locator] = await sections.all()

    return tables


@screenshot_on_timeout(f"{ERROR_DIR}/{datetime.now()}_{INSTITUTION}.png")
async def parse_accounts_summary(page: Page, table: Locator) -> pd.DataFrame:
    """
    Takes a details section as a web element from the Chase account details page and turns it into a pandas df
    :param page: The browser application
    :param table: The section as a web element
    :return: A pandas dataframe of the section's label/value tiles
    """

    # Verify page is loaded
    await page.wait_for_load_state("domcontentloaded")

    section_title: str = await table.locator(
        DETAILS_SECTION_TITLE_SELECTOR
    ).first.text_content(timeout=TIMEOUT)
    log.debug(f"Parsing details section: {section_title.strip()}")

    # Each tile is a label wrapper div followed by a value div
    tbl: Dict = {}
    tiles: List[Locator] = await table.locator(DETAILS_TILE_SELECTOR).all()
    for tile in tiles:
        label_wrapper: Locator = tile.locator(DETAILS_LABEL_SELECTOR)
        if await label_wrapper.count() == 0:
            # Link-only rows ("Go to Ultimate Rewards", ...) carry no label
            continue

        # Tooltip labels ("Available credit", "Total credit limit", ...) live in
        # <mds-definition-link> shadow DOM; read its definition-text attribute instead.
        definition_link: Locator = label_wrapper.locator("mds-definition-link")
        if await definition_link.count() > 0:
            label: str = await definition_link.first.get_attribute("definition-text")
        else:
            label: str = await label_wrapper.text_content()
        label: str = (label or "").strip()
        if len(label) == 0:
            continue

        value_element: Locator = tile.locator(
            f"xpath=./div[not(@data-testid='details-label-wrapper')]"
        )
        if await value_element.count() == 0:
            continue
        value: str = await value_element.first.text_content()

        tbl[label] = [(value or "").strip()]

    # Make a df from the dict
    df: pd.DataFrame = pd.DataFrame(data=tbl)

    # Take out non-numbers/decimals
    df: pd.DataFrame = df.replace(to_replace=r"[^0-9\.]+", value="", regex=True)

    # Drop any all-null columns
    df: pd.DataFrame = df.dropna(axis=1, how="all")

    # Make sure that balance column is numeric
    if "Current balance" in df.columns:
        df["Current balance"]: pd.DataFrame = pd.to_numeric(df["Current balance"])

    return df


async def run(
    playwright: Playwright,
    username: str,
    password: str,
    prometheus: bool = False,
    mfa_auth: ChaseMfaAuth = None,
) -> Union[List[pd.DataFrame], Tuple[List[PrometheusMetric], List[PrometheusMetric]]]:
    """
    Gets the accounts info for a given user/pass as a list of pandas dataframes
    :param playwright: The playwright object for running this script
    :param username: Your username for logging in
    :param password: Your password for logging in
    :param prometheus: True/False value for exporting as Prometheus-friendly exposition
    :param mfa_auth: A typed dict containing an int representation of the MFA contact opt. and a dir containing the OTP
    :return: A list of pandas dataframes of accounts info tables
    """
    # Instantiate browser
    browser: BrowserContext = await playwright.chromium.launch_persistent_context(
        user_data_dir=str(),
        channel="chrome",
        headless=False,
        no_viewport=True,
    )
    page: Page = await browser.new_page()

    # Navigate to the logon page and submit credentials
    await logon(page, username, password)

    if "auth" in page.url:
        await wait_for_redirect(page)

    # Handle MFA if prompted
    if await is_mfa_redirect(page):
        await handle_mfa_redirect(page, mfa_auth)

    # Handle MFA if prompted
    if await is_mfa_redirect_alternate(page):
        await handle_mfa_redirect_alternate(page, password, mfa_auth)

    await page.wait_for_load_state("domcontentloaded")

    # Handle contact information prompt
    if await is_contact_information_prompt(page):
        await handle_contact_information_prompt(page)

    # Handle Update Income interstitial
    if await is_update_income_prompt(page):
        await handle_update_income_prompt(page)

    # Navigate the site and download the accounts data
    await seek_accounts_data(page)

    # Get the account number from the current page
    account_number: str = await get_account_number(page)

    # Process tables
    tables: List[Locator] = await get_detail_tables(page)

    # Tile VALUES load async after the section structure renders; parsing too
    # early reads an empty "Current balance" -> NaN metric (intermittent
    # extract-stall). Wait for the balance value to contain a digit first.
    balance_value: Locator = (
        page.locator(DETAILS_TILE_SELECTOR)
        .filter(has=page.locator(DETAILS_LABEL_SELECTOR, has_text="Current balance"))
        .locator("xpath=./div[not(@data-testid='details-label-wrapper')]")
        .first
    )
    if await balance_value.count() > 0:
        try:
            await expect(balance_value).to_have_text(
                re.compile(r"\d"), timeout=TIMEOUT
            )
        except AssertionError:
            log.warning("Current balance value did not populate before parse.")

    return_tables: List = list()
    for t in tables:
        parsed_table: pd.DataFrame = await parse_accounts_summary(page, t)
        parsed_table["account"]: pd.DataFrame = account_number
        parsed_table["account_type"]: pd.DataFrame = "credit"
        parsed_table["symbol"]: pd.DataFrame = SYMBOL
        if "Current balance" in parsed_table.columns:
            parsed_table["usd_value"]: pd.DataFrame = 1.0
        return_tables.append(parsed_table)

    # Clean up
    log.info("Closing page instance...")
    await page.close()

    # Convert to Prometheus exposition if flag is set
    if prometheus:
        balances: List[PrometheusMetric] = convert_to_prometheus(
            return_tables,
            INSTITUTION,
            "account",
            "symbol",
            "Current balance",
            "account_type",
        )

        asset_values: List[PrometheusMetric] = convert_to_prometheus(
            return_tables,
            INSTITUTION,
            "account",
            "symbol",
            "usd_value",
            "account_type",
        )

        return_tables: Tuple[List[PrometheusMetric], List[PrometheusMetric]] = (
            balances,
            asset_values,
        )

    # Return list of pandas df
    return return_tables


async def get_accounts_info(
    username: str,
    password: str,
    prometheus: bool = False,
    mfa_auth: ChaseMfaAuth = None,
) -> Union[List[pd.DataFrame], Tuple[List[PrometheusMetric], List[PrometheusMetric]]]:
    """
    Gets the accounts info for a given user/pass as a list of pandas dataframes
    :param username: Your username for logging in
    :param password: Your password for logging in
    :param prometheus: True/False value for exporting as Prometheus-friendly exposition
    :param mfa_auth: A typed dict containing an int representation of the MFA contact opt. and a dir containing the OTP
    :return: A list of pandas dataframes of accounts info tables
    """
    # Instantiate the virtual display
    with Display(visible=False, size=(1280, 720)):
        async with async_playwright() as playwright:
            return await run(playwright, username, password, prometheus, mfa_auth)
