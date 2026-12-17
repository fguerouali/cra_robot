from __future__ import annotations

import sys
import threading
import time
import unicodedata
from calendar import month_name
from difflib import get_close_matches
from shutil import rmtree
from pathlib import Path
from re import sub

from pypdf import PdfWriter
from paths import DOWNLOADS
from signature import has_signature, sign_pdf
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    ElementNotInteractableException,
    NoSuchWindowException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

SIGNED_IN_TEXT = "CRA AttijariView"
SIGN_IN_URLS = ("login.microsoftonline.com", "login.live.com", "login.windows.net", "app.powerbi.com/singleSignOn")

RESOURCE_FILTER = "Ressource"
MONTH_FILTER = "Mois_Année"
WEEK_FILTER = "Num_Semaine"
PROJECT_FILTER = "Projet"
FILTER_LABELS = {
    RESOURCE_FILTER: "the resource list",
    MONTH_FILTER: "the month list",
    WEEK_FILTER: "the week list",
    PROJECT_FILTER: "the project list",
}
PAGE_MENSUEL = "Mensuel"
PAGE_HEBDOMADAIRE = "Hebdomadaire"
PAGE_LABELS = {PAGE_MENSUEL: "monthly", PAGE_HEBDOMADAIRE: "weekly"}
CURRENT_PAGE_LABELS = ("only export current page", "exporter uniquement la page active")
_PDF_ITEM_LABELS = (
    "pdf",
    "pdf (.pdf)",
    "fichier pdf",
    "export to pdf",
    "exporter au format pdf",
    "exporter en pdf",
)
CLEAR_BUTTON_XPATH = (
    ".//button[contains(@class, 'pbi-glyph-eraser') and not(@disabled) and not(@aria-disabled='true')]"
)
_SELECT_ALL = {"select all", "sélectionner tout"}


_stop_run = threading.Event()


def stop_requested() -> bool:
    return _stop_run.is_set()


def mark_stop() -> None:
    _stop_run.set()


def clear_stop() -> None:
    _stop_run.clear()


def say(message: str) -> None:
    """A progress line for the person running the export (shown in the app's logs)."""
    print(message, flush=True)


def debug(message: str) -> None:
    """Technical detail for the terminal only."""
    print(message, file=sys.stderr, flush=True)


def month_label(month_value: str) -> str:
    """'07/2026' -> 'July 2026'."""
    month, _, year = month_value.partition("/")
    return f"{month_name[int(month)]} {year}" if month.isdigit() and 1 <= int(month) <= 12 else month_value


def workflow(
    driver: WebDriver,
    secrets: dict,
    resource_name: str,
    month_value: str,
    stamp: dict | None = None,
    projects: list[str] | None = None,
) -> list[Path]:
    output_folder = _output_folder(resource_name, month_value)
    file_stem = _file_stem(resource_name, month_value)
    started = time.time()
    try:
        month = month_label(month_value)
        chosen = [project for project in (projects or []) if project]
        say("Opening Power BI")
        driver.get("https://app.powerbi.com/home")
        _wait_for_sign_in(driver)
        _open_cra_report(driver)
        _open_report_page(driver, PAGE_MENSUEL)
        _set_resource_month(driver, resource_name, month_value)
        applied = _apply_projects(driver, chosen)
        scope = f" · {', '.join(applied)}" if applied else ""
        say(f"Showing {resource_name} for {month}{scope}")
        say("Downloading the monthly PDF")
        saved = [_export_current_page(driver, output_folder, file_stem)]
        if stop_requested():
            raise RuntimeError("Stopped")
        _open_report_page(driver, PAGE_HEBDOMADAIRE)
        _set_resource_month(driver, resource_name, month_value)
        _apply_projects(driver, chosen, announce=False)
        week_values = _week_values(driver)
        say(f"Found {len(week_values)} week{'s' if len(week_values) != 1 else ''} in {month}")
        weeks = []
        for number, week in enumerate(week_values, start=1):
            if stop_requested():
                raise RuntimeError("Stopped")
            _select_only_week(driver, week)
            _expand_weekly_activities(driver, week, resource_name)
            say(f"Downloading week {week} ({number} of {len(week_values)})")
            weeks.append(_export_current_page(driver, output_folder, file_stem, week))
        if len(weeks) > 1:
            say(f"Combining the {len(weeks)} weekly PDFs into one")
        saved.append(_merge_weeks(weeks, output_folder, file_stem))
        if has_signature():
            say("Adding your signature to the monthly PDF")
            options = stamp or {}
            sign_pdf(
                saved[0],
                name=str(options.get("signer_name") or resource_name),
                include_name=options.get("include_name", True),
                include_datetime=options.get("include_datetime", True),
            )
        for path in saved:
            debug(f"Saved {path.name}")
        return saved
    finally:
        _cleanup_temporary_files(output_folder, started)


class SignInRequired(RuntimeError):
    """Power BI showed a sign-in page, which an export cannot get past on its own."""


def sign_in_requested(driver: WebDriver) -> bool:
    url = driver.current_url
    if any(part in url for part in SIGN_IN_URLS):
        return True
    return bool(driver.find_elements(By.CSS_SELECTOR, "input[name='loginfmt'], input[type='email']"))


def _wait_for_sign_in(driver: WebDriver, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sign_in_requested(driver):
            raise SignInRequired("Power BI is logged out. Sign in from the app, then run again.")
        body = driver.execute_script("return document.body ? document.body.innerText : ''")
        if body is None:
            # Chromedriver answers with nothing once the window is gone.
            raise NoSuchWindowException("The browser window was closed")
        if SIGNED_IN_TEXT in body:
            say("Connected to Power BI")
            return
        time.sleep(1)
    raise RuntimeError("Power BI took too long to open. Try again.")


def _cleanup_temporary_files(output_folder: Path, started: float) -> None:
    week_folder = output_folder / ".weeks"
    if week_folder.exists():
        rmtree(week_folder)
    remove_empty_folders(output_folder)
    for pattern in ("*.crdownload", "*.tmp"):
        for path in DOWNLOADS.glob(pattern):
            path.unlink(missing_ok=True)
    for path in DOWNLOADS.glob("*.pdf"):
        if path.stat().st_mtime >= started - 1:
            path.unlink(missing_ok=True)


def remove_empty_folders(folder: Path) -> None:
    """Remove `folder` and its parents up to DOWNLOADS while they hold nothing but Finder metadata."""
    root = DOWNLOADS.resolve()
    folder = folder.resolve()
    while folder != root and root in folder.parents and folder.is_dir():
        if any(child.name != ".DS_Store" for child in folder.iterdir()):
            return
        (folder / ".DS_Store").unlink(missing_ok=True)
        folder.rmdir()
        folder = folder.parent


def _open_cra_report(driver: WebDriver, timeout: float = 60) -> None:
    """Open the report from the home page body: Recommended card first, then the Name table row."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sign_in_requested(driver):
            raise SignInRequired("Power BI is logged out. Sign in from the app, then run again.")
        target = _cra_home_link(driver)
        if target is not None:
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", target)
            try:
                _click(target, "the CRA AttijariView report")
            except RuntimeError:
                try:
                    _js_click(driver, target, "the CRA AttijariView report")
                except RuntimeError:
                    time.sleep(0.4)
                    continue
            try:
                WebDriverWait(driver, 8).until(_cra_report_opened)
                return
            except TimeoutException:
                pass
        _scroll_home(driver)
        time.sleep(0.4)
    raise RuntimeError("Could not click the CRA AttijariView report. It did not appear in time.")


def _cra_report_opened(driver: WebDriver) -> bool:
    if driver.find_elements(By.XPATH, f"//mat-action-list/button[normalize-space()='{PAGE_MENSUEL}']"):
        return True
    path = (driver.current_url or "").split("?", 1)[0].casefold().rstrip("/")
    return not path.endswith("/home")


def _scroll_home(driver: WebDriver) -> None:
    driver.execute_script(
        "const main = document.querySelector('main, [role=\"main\"]') || document.scrollingElement;"
        "if (main) main.scrollBy(0, Math.max(main.clientHeight || 0, 360));"
    )


def _cra_home_link(driver: WebDriver) -> WebElement | None:
    try:
        return driver.execute_script(
            """
            const name = arguments[0];
            const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
            const firstLine = (el) => norm((el.innerText || el.textContent || '').split('\\n')[0]);
            const isNav = (el) => !!(el.closest('nav, [id*="navbar"], [id*="Navbar"], [id*="leftNav"], [id*="LeftNav"]'));
            const visible = (el) => {
              if (!el) return false;
              const r = el.getBoundingClientRect();
              const st = getComputedStyle(el);
              return r.width > 4 && r.height > 4 && st.visibility !== 'hidden' && st.display !== 'none';
            };
            const labeled = (el) => {
              const title = norm(el.getAttribute('title'));
              const label = norm(el.getAttribute('aria-label'));
              const line = firstLine(el);
              return title === name || label === name || line === name;
            };
            const headingAbove = (el) => {
              const top = el.getBoundingClientRect().top;
              let best = '', dist = Infinity;
              document.querySelectorAll('h1, h2, h3, h4, [role="heading"]').forEach((h) => {
                const ht = h.getBoundingClientRect().top;
                if (ht <= top + 8) {
                  const d = top - ht;
                  if (d < dist) { dist = d; best = norm(h.textContent); }
                }
              });
              return best;
            };

            const clickables = [...document.querySelectorAll('a, button, [role="link"]')]
              .filter((el) => visible(el) && !isNav(el) && labeled(el));
            const recommended = clickables.find((el) => /recommended/i.test(headingAbove(el)));
            if (recommended) return recommended;
            const inTable = clickables.find((el) => el.closest('[role="grid"], [role="table"], table'));
            if (inTable) return inTable;

            const rows = [...document.querySelectorAll('[role="row"], tr')].filter((row) => {
              if (isNav(row) || !visible(row)) return false;
              return [...row.querySelectorAll('[role="gridcell"], td, a, span')].some((cell) => firstLine(cell) === name);
            });
            if (rows.length) {
              const link = rows[0].querySelector('a, [role="link"], button');
              if (link && visible(link)) return link;
              return rows[0];
            }
            return clickables[0] || null;
            """,
            SIGNED_IN_TEXT,
        )
    except WebDriverException:
        return None


def _click(element: WebElement, name: str) -> None:
    try:
        element.click()
    except (ElementClickInterceptedException, ElementNotInteractableException, StaleElementReferenceException) as exc:
        raise RuntimeError(f"Could not click {name}.") from exc


def _js_click(driver: WebDriver, element: WebElement, name: str) -> None:
    try:
        driver.execute_script("arguments[0].click()", element)
    except WebDriverException as exc:
        raise RuntimeError(f"Could not click {name}.") from exc


def _wait_click(driver: WebDriver, locator: tuple, name: str, timeout: float = 30) -> WebElement:
    try:
        element = WebDriverWait(driver, timeout).until(EC.element_to_be_clickable(locator))
    except TimeoutException:
        raise RuntimeError(f"Could not click {name}. It did not appear in time.") from None
    _click(element, name)
    return element


def _open_report_page(driver: WebDriver, name: str) -> None:
    locator = (By.XPATH, f"//mat-action-list/button[normalize-space()='{name}']")
    _wait_click(driver, locator, f"the {PAGE_LABELS.get(name, name)} report", 30)
    WebDriverWait(driver, 30).until(lambda d: (d.find_element(*locator).get_attribute("aria-selected") or "").lower() == "true")
    WebDriverWait(driver, 60).until(EC.presence_of_element_located((By.CSS_SELECTOR, "div.filterPaneModern")))
    say(f"Opened the {PAGE_LABELS.get(name, name)} report")


def _control_script() -> str:
    """The ribbon button's accessible name is PDF. 'Plus d'options' is the app launcher, not this button."""
    return """
        const wanted = arguments[0];
        const norm = (value) => (value || '')
          .replace(/[\\u2019\\u2018]/g, "'")
          .normalize('NFD').replace(/[\\u0300-\\u036f]/g, '')
          .replace(/\\s+/g, ' ').trim().toLowerCase();
        const visible = (el) => {
          const rect = el.getBoundingClientRect();
          const style = getComputedStyle(el);
          return rect.width > 4 && rect.height > 4 && style.visibility !== 'hidden' && style.display !== 'none';
        };
        const line = (el) => norm((el.innerText || el.textContent || '').split('\\n')[0]);
        const access = (el) => norm(el.getAttribute('aria-label') || el.getAttribute('title') || '');
        const nodes = [...document.querySelectorAll('button, [role="button"], [role="menuitem"]')].filter(visible);
        for (const node of nodes) {
          const caption = line(node);
          const name = access(node);
          if (node.id === 'pdf' || caption === 'pdf' || wanted.includes(caption) || wanted.includes(name)) return node;
          if (name === 'pdf' || name.endsWith(' pdf') || name.includes('export to pdf') || name.includes('exporter au format pdf') || name.includes('exporter en pdf')) return node;
        }
        return null;
    """


def _find_pdf_item(driver: WebDriver) -> WebElement | None:
    try:
        found = driver.execute_script(_control_script(), list(_PDF_ITEM_LABELS))
    except WebDriverException:
        found = None
    if found is not None:
        return found
    for element in driver.find_elements(By.ID, "pdf"):
        try:
            if element.is_displayed():
                return element
        except WebDriverException:
            continue
    return None


def _ribbon_overflow(driver: WebDriver) -> WebElement | None:
    """The ribbon hides PDF when the window is narrow. This is that overflow, not the app launcher."""
    try:
        button = driver.find_element(By.ID, "RibbonOverflowMenu-overflow")
    except WebDriverException:
        return None
    try:
        return button if button.is_displayed() else None
    except WebDriverException:
        return None


def _wait_pdf_button(driver: WebDriver, timeout: float = 20) -> WebElement:
    """The ribbon button is #pdf, caption PDF. A narrow window parks it in the ribbon overflow."""
    deadline = time.monotonic() + timeout
    opened = False
    while time.monotonic() < deadline:
        found = _find_pdf_item(driver)
        if found is not None:
            return found
        if not opened:
            overflow = _ribbon_overflow(driver)
            if overflow is not None:
                _js_click(driver, overflow, "the Export menu")
                opened = True
        time.sleep(0.4)
    raise RuntimeError("Could not click the Export to PDF button. It did not appear in time.")


def _export_current_page(
    driver: WebDriver,
    output_folder: Path,
    file_stem: str,
    week: str | None = None,
) -> Path:
    DOWNLOADS.mkdir(exist_ok=True)
    pdf_button = _wait_pdf_button(driver)
    _js_click(driver, pdf_button, "the Export to PDF button")
    try:
        checkbox = WebDriverWait(driver, 20).until(lambda d: _current_page_box(d))
    except TimeoutException:
        raise RuntimeError("Could not click the current page option. It did not appear in time.") from None
    if _box_checked(checkbox) != "true":
        _js_click(driver, checkbox, "the current page option")
        WebDriverWait(driver, 10).until(lambda d: _box_checked(_current_page_box(d)) == "true")
    started = time.time()
    _click(_export_button(driver), "the Export button")
    debug(f"Export started for {f'week {week}' if week else 'the month'}")
    saved = _place_pdf(_wait_for_pdf(started), output_folder, file_stem, week)
    driver.switch_to.active_element.send_keys(Keys.ESCAPE)
    return saved


def _export_button(driver: WebDriver) -> WebElement:
    for element in driver.find_elements(By.ID, "okButton"):
        if element.is_displayed():
            return element
    for text in ("Export", "Exporter"):
        for element in driver.find_elements(By.XPATH, f"//button[normalize-space()='{text}']"):
            if element.is_displayed():
                return element
    raise RuntimeError("Power BI's export window did not show an Export button. Try again in a moment.")


def _current_page_box(driver: WebDriver) -> WebElement | None:
    """The 'current page only' checkbox. Power BI labels it in the browser's language."""
    return driver.execute_script(
        """
        const wanted = arguments[0];
        const norm = (value) => (value || '').replace(/\\s+/g, ' ').trim().toLowerCase();
        const labelled = document.querySelector(
          'input[aria-label="Only export current page"], input[aria-label="Exporter uniquement la page active"]'
        );
        if (labelled) return labelled;
        for (const node of document.querySelectorAll('label')) {
          if (!wanted.includes(norm(node.innerText))) continue;
          const root = node.closest('div') || node.parentElement;
          return node.querySelector('input, [role="checkbox"]')
            || (root && root.querySelector('input, [role="checkbox"]'))
            || node;
        }
        return null;
        """,
        list(CURRENT_PAGE_LABELS),
    )


def _box_checked(element: WebElement | None) -> str:
    if element is None:
        return ""
    value = (element.get_attribute("aria-checked") or "").lower()
    if value:
        return value
    try:
        host = element.find_element(By.XPATH, "ancestor-or-self::*[@aria-checked][1]")
    except WebDriverException:
        return ""
    return (host.get_attribute("aria-checked") or "").lower()


def _is_select_all(text: str) -> bool:
    return text.casefold() in _SELECT_ALL


def _safe_segment(value: str) -> str:
    cleaned = sub(r"[^\w .-]+", "_", value, flags=0).strip(" .")
    return cleaned or "unknown"


def _output_folder(resource_name: str, month_value: str) -> Path:
    """One folder per resource and month; re-running the same month refreshes its files."""
    month = month_value.replace("/", "-").replace("\\", "-")
    return DOWNLOADS / _safe_segment(resource_name) / month


def _file_stem(resource_name: str, month_value: str) -> str:
    month = month_value.replace("/", "-").replace("\\", "-")
    return f"CRA_{_safe_segment(resource_name)}_{month}"


def _place_pdf(source: Path, output_folder: Path, file_stem: str, week: str | None = None) -> Path:
    if week:
        folder = output_folder / ".weeks"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{week}.pdf"
    else:
        output_folder.mkdir(parents=True, exist_ok=True)
        target = output_folder / f"{file_stem}.pdf"
    if target.exists():
        target.unlink()
    source.rename(target)
    return target


def _merge_weeks(pages: list[Path], output_folder: Path, file_stem: str) -> Path:
    target = output_folder / f"{file_stem}_hebdo.pdf"
    _merge_pdfs(pages, target)
    for page in pages:
        page.unlink()
    week_folder = pages[0].parent if pages else None
    if week_folder is not None and week_folder.name == ".weeks":
        week_folder.rmdir()
    return target


def _merge_pdfs(sources: list[Path], target: Path) -> None:
    writer = PdfWriter()
    for source in sources:
        writer.append(str(source))
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    with target.open("wb") as handle:
        writer.write(handle)
    writer.close()


def _set_resource_month(driver: WebDriver, resource_name: str, month_value: str) -> None:
    """Clear each filter with its own eraser, then pick resource and month."""
    for name in (WEEK_FILTER, MONTH_FILTER, RESOURCE_FILTER):
        _clear_filter(driver, name)
    _select_only_filter_value(driver, RESOURCE_FILTER, resource_name, search=True)
    _clear_filter(driver, MONTH_FILTER)
    _clear_filter(driver, WEEK_FILTER)
    _select_only_filter_value(driver, MONTH_FILTER, month_value, search=False)
    _clear_filter(driver, WEEK_FILTER)


def _apply_projects(driver: WebDriver, projects: list[str], announce: bool = True) -> list[str]:
    """Limit the Projet slicer to the projects that exist. Missing names are skipped.

    An empty list, or a list whose names are all absent, exports every project.
    """
    if not projects:
        _clear_filter(driver, PROJECT_FILTER)
        return []
    available = [project for project in projects if _project_is_listed(driver, project)]
    for project in projects:
        if announce and project not in available:
            say(f"Skipping {project} · not in the Projet filter")
    if not available:
        _clear_filter(driver, PROJECT_FILTER)
        if announce:
            say("No chosen project is in the report. Exporting every project.")
        return []
    selected: list[str] = []
    for project in available:
        try:
            if not selected:
                _select_only_filter_value(driver, PROJECT_FILTER, project, search=True)
            else:
                _add_filter_value(driver, PROJECT_FILTER, project)
        except RuntimeError:
            if announce:
                say(f"Skipping {project} · not in the Projet filter")
            continue
        selected.append(project)
    if not selected:
        _clear_filter(driver, PROJECT_FILTER)
        if announce:
            say("No chosen project is in the report. Exporting every project.")
    return selected


def _project_is_listed(driver: WebDriver, value: str) -> bool:
    """Search the Projet slicer once. A missing name returns immediately instead of failing the export."""
    card = _expand_filter(driver, PROJECT_FILTER)
    _search_filter(card, max(value.split(), key=len))
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if _value_row(_filter_card(driver, PROJECT_FILTER), value) is not None:
            _clear_search(_filter_card(driver, PROJECT_FILTER))
            return True
        time.sleep(0.3)
    _clear_search(_filter_card(driver, PROJECT_FILTER))
    return False


def _clear_filter_button(card: WebElement | None) -> WebElement | None:
    """That filter card's own eraser, only when Power BI has it turned on."""
    if card is None:
        return None
    try:
        for button in card.find_elements(By.XPATH, CLEAR_BUTTON_XPATH):
            if button.is_displayed() and button.is_enabled():
                return button
    except StaleElementReferenceException:
        return None
    return None


def _clear_filter(driver: WebDriver, filter_name: str) -> None:
    """Click this filter's Clear button. If it is greyed out, the card is already (All)."""
    label = FILTER_LABELS.get(filter_name, filter_name)
    WebDriverWait(driver, 20).until(lambda d: _filter_card(d, filter_name))
    card = _expand_filter(driver, filter_name)
    button = _clear_filter_button(card)
    if button is None:
        debug(f"{filter_name}: already all")
        return
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", button)
    try:
        _click(button, f"Clear on {label}")
    except RuntimeError:
        _js_click(driver, button, f"Clear on {label}")
    WebDriverWait(driver, 20).until(lambda d: _clear_filter_button(_filter_card(d, filter_name)) is None)
    debug(f"{filter_name}: cleared")


def _week_values(driver: WebDriver) -> list[str]:
    seen: list[str] = []
    stable = 0
    region = None
    for _ in range(12):
        card = _expand_filter(driver, WEEK_FILTER)
        if region is None:
            regions = card.find_elements(By.CSS_SELECTOR, ".scrollRegion")
            region = regions[0] if regions else None
            if region is not None:
                driver.execute_script("arguments[0].scrollTop = 0", region)
        before = len(seen)
        for text, _, _ in _week_rows(driver):
            if text and not _is_select_all(text) and text not in seen:
                seen.append(text)
        if region is not None:
            driver.execute_script(
                "arguments[0].scrollTop = arguments[0].scrollTop + Math.max(arguments[0].clientHeight, 40)",
                region,
            )
        stable = stable + 1 if seen and len(seen) == before else 0
        if stable >= 2:
            break
        time.sleep(0.4)
    if not seen:
        raise RuntimeError("The weekly report lists no weeks for this month.")
    return sorted(seen, key=lambda value: int(value) if value.isdigit() else value)


def _expand_weekly_activities(driver: WebDriver, week: str, resource_name: str) -> None:
    """Open the resource row one level, so the weekly PDF shows the project.

    A minus, or a project already visible under the name, means the row is open
    and must not be clicked again.
    """
    say(f"Expanding the activities for week {week}")
    deadline = time.monotonic() + 25
    clicks = 0
    clicked_at = 0.0
    try:
        while time.monotonic() < deadline:
            kind, button, origin = _name_row(driver, resource_name)
            if kind == "minus":
                return
            if kind != "plus" or button is None or clicks >= 4 or time.monotonic() - clicked_at < 1.5:
                time.sleep(0.4)
                continue
            _press(driver, button, origin)
            clicks += 1
            clicked_at = time.monotonic()
            time.sleep(1.0)
            if clicks == 1 and _name_row(driver, resource_name)[0] == "plus":
                _press_expand_level(driver)
        kind, _, _ = _name_row(driver, resource_name)
        if kind == "minus":
            return
        raise RuntimeError(f"Could not expand the activities for week {week}. The plus next to the name did not open.")
    finally:
        driver.switch_to.default_content()


def _press(driver: WebDriver, button: WebElement, origin: tuple[float, float]) -> None:
    """Click the matrix plus. A scripted click is ignored, so the pointer goes through Chrome itself."""
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center', inline:'center'})", button)
    except WebDriverException:
        pass
    try:
        left, top, width, height = driver.execute_script(
            "const r = arguments[0].getBoundingClientRect(); return [r.left, r.top, r.width, r.height];",
            button,
        )
    except WebDriverException:
        return
    x = origin[0] + float(left) + (12 if float(width) > 70 else float(width) / 2)
    y = origin[1] + float(top) + float(height) / 2
    for event_type, buttons, count in (("mouseMoved", 0, 0), ("mousePressed", 1, 1), ("mouseReleased", 0, 1)):
        try:
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent",
                {"type": event_type, "x": x, "y": y, "button": "left", "buttons": buttons, "clickCount": count},
            )
        except WebDriverException:
            return


def _press_expand_level(driver: WebDriver) -> None:
    """Use the matrix command that opens every visible row by one level."""
    driver.switch_to.default_content()
    button = _expand_level_button(driver, 0)
    if button is None:
        return
    try:
        button.click()
    except WebDriverException:
        pass


_PLUS_JS = """
const wanted = arguments[0];
const norm = (value) => (value || "")
  .normalize("NFD").replace(/[\\u0300-\\u036f]/g, "")
  .replace(/\\s+/g, " ").trim().toLowerCase();
const target = norm(wanted);
const shown = (el) => {
  if (!el || el.closest(".filterPaneModern, .slicerContainer, nav")) return false;
  const box = el.getBoundingClientRect();
  const style = getComputedStyle(el);
  return box.width > 4 && box.height > 4 && style.visibility !== "hidden" && style.display !== "none";
};
const own = (el) => norm([...el.childNodes].filter((node) => node.nodeType === 3).map((node) => node.textContent).join(" "));
const textOf = (el) => (own(el) || (el.children.length ? "" : norm(el.textContent))).replace(/^[+\\u2212\\u2013-]\\s*/, "");
function* nodes(root) {
  const all = root.querySelectorAll ? root.querySelectorAll("*") : [];
  for (const el of all) {
    yield el;
    if (el.shadowRoot) yield* nodes(el.shadowRoot);
  }
}
const parentOf = (el) => el.parentElement || (el.getRootNode && el.getRootNode().host) || null;
let label = null;
for (const el of nodes(document)) {
  if (textOf(el) !== target || !shown(el)) continue;
  if (!label || el.getBoundingClientRect().width < label.getBoundingClientRect().width) label = el;
}
if (!label) return null;
const nameBox = label.getBoundingClientRect();
const projectOpen = [...nodes(document)].some((el) => {
  const text = own(el);
  if (!text || text === target || text === "total" || text === "ressource" || /^[\\d.,]+$/.test(text) || !shown(el)) return false;
  const box = el.getBoundingClientRect();
  return box.top >= nameBox.bottom - 2 && box.top < nameBox.bottom + 48 && box.left < nameBox.right + 40 && box.left > nameBox.left - 40;
});
if (projectOpen) return ["minus", label];
const nameMid = nameBox.top + nameBox.height / 2;
const scope = [];
let node = label;
for (let depth = 0; depth < 8 && node; depth += 1) {
  scope.push(node);
  if (node.querySelectorAll) scope.push(...node.querySelectorAll("*"));
  node = parentOf(node);
}
const cls = (el) => String((el.className && el.className.baseVal) || el.className || "");
const candidates = scope.filter((el) => {
  if (el === label || !shown(el)) return false;
  const box = el.getBoundingClientRect();
  const mid = box.top + box.height / 2;
  if (box.width > 48 || box.height > 48) return false;
  if (Math.abs(mid - nameMid) > 18 || box.left + box.width / 2 > nameBox.left + 8) return false;
  const mark = norm(cls(el) + " " + (el.getAttribute("aria-label") || "") + " " + (el.getAttribute("title") || ""));
  return Boolean(el.getAttribute("aria-expanded") || el.getAttribute("role") === "button" || /plus|minus|chevron|expand|develop|reduire|collapse/.test(mark));
});
candidates.sort((a, b) => (a.getBoundingClientRect().width * a.getBoundingClientRect().height) - (b.getBoundingClientRect().width * b.getBoundingClientRect().height));
const button = candidates[0] || label;
const mark = norm(cls(button) + " " + (button.getAttribute("aria-label") || "") + " " + (button.getAttribute("title") || ""));
const expanded = button.getAttribute("aria-expanded") || "";
const aria = norm((button.getAttribute("aria-label") || "") + " " + (button.getAttribute("title") || ""));
if (expanded === "true" || /explore-content-minus|content-single-minus|chevrondown/.test(mark) || /^reduire|^collapse/.test(aria)) return ["minus", button];
return ["plus", button];
"""

_OPEN_JS = """
const wanted = arguments[0];
const norm = (value) => (value || "")
  .normalize("NFD").replace(/[\\u0300-\\u036f]/g, "")
  .replace(/\\s+/g, " ").trim().toLowerCase();
const target = norm(wanted);
const shown = (el) => {
  if (!el || el.closest(".filterPaneModern, .slicerContainer, nav")) return false;
  const box = el.getBoundingClientRect();
  const style = getComputedStyle(el);
  return box.width > 4 && box.height > 4 && style.visibility !== "hidden" && style.display !== "none";
};
const own = (el) => norm([...el.childNodes].filter((node) => node.nodeType === 3).map((node) => node.textContent).join(" "));
let label = null;
for (const el of document.querySelectorAll("div, span, td")) {
  const text = own(el) || (el.children.length ? "" : norm(el.textContent));
  if (text !== target || !shown(el)) continue;
  if (!label || el.getBoundingClientRect().width < label.getBoundingClientRect().width) label = el;
}
if (!label) return false;
const top = label.getBoundingClientRect().bottom;
for (const el of document.querySelectorAll("div, span, td")) {
  const text = own(el);
  if (!text || text === target || text === "total" || /^[\\d.,]+$/.test(text) || !shown(el)) continue;
  const box = el.getBoundingClientRect();
  if (box.top >= top - 2 && box.top < top + 80 && box.left >= label.getBoundingClientRect().left - 30) return true;
}
return false;
"""


def _name_row(driver: WebDriver, resource_name: str) -> tuple[str, WebElement | None, tuple[float, float]]:
    """plus, minus, or none for the icon beside the resource name, and where its frame sits."""
    driver.switch_to.default_content()
    return _name_row_here(driver, resource_name, 0, (0.0, 0.0))


def _name_row_here(
    driver: WebDriver, resource_name: str, depth: int, origin: tuple[float, float]
) -> tuple[str, WebElement | None, tuple[float, float]]:
    try:
        found = driver.execute_script(_PLUS_JS, resource_name)
    except WebDriverException:
        found = None
    if found:
        return str(found[0]), found[1], origin
    if depth >= 4:
        return "none", None, origin
    for frame in driver.find_elements(By.CSS_SELECTOR, "iframe"):
        try:
            left, top = driver.execute_script(
                "const r = arguments[0].getBoundingClientRect(); return [r.left, r.top];",
                frame,
            )
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        state, button, point = _name_row_here(
            driver, resource_name, depth + 1, (origin[0] + float(left), origin[1] + float(top))
        )
        if state != "none":
            return state, button, point
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return "none", None, origin
    return "none", None, origin


_LEVEL_JS = """
const norm = (value) => (value || "")
  .normalize("NFD").replace(/[\\u0300-\\u036f]/g, "")
  .replace(/\\s+/g, " ").trim().toLowerCase();
const labels = [
  "expand all down one level",
  "developper tout d un niveau",
  "developper tout d'un niveau",
  "tout developper d un niveau",
];
function* nodes(root) {
  const all = root.querySelectorAll ? root.querySelectorAll("*") : [];
  for (const el of all) {
    yield el;
    if (el.shadowRoot) yield* nodes(el.shadowRoot);
  }
}
for (const el of nodes(document)) {
  const text = norm([el.getAttribute("aria-label"), el.getAttribute("title"), el.textContent].filter(Boolean).join(" "));
  if (!labels.some((label) => text === label || text.startsWith(label))) continue;
  const box = el.getBoundingClientRect();
  if (box.width > 2 && box.height > 2) return el;
}
return null;
"""


def _expand_level_button(driver: WebDriver, depth: int):
    try:
        found = driver.execute_script(_LEVEL_JS)
    except WebDriverException:
        found = None
    if found is not None:
        return found
    if depth >= 4:
        return None
    for frame in driver.find_elements(By.CSS_SELECTOR, "iframe"):
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found = _expand_level_button(driver, depth + 1)
        if found is not None:
            return found
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return None
    return None


def _plus_beside_name(driver: WebDriver, resource_name: str):
    return _name_row(driver, resource_name)[1]


def _plus_here(driver: WebDriver, resource_name: str, depth: int):
    try:
        found = driver.execute_script(_PLUS_JS, resource_name)
    except WebDriverException:
        found = None
    if found and found[1] is not None:
        return found[1]
    if depth >= 4:
        return None
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found = _plus_here(driver, resource_name, depth + 1)
        if found is not None:
            return found
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return None
    return None


def _activities_visible(driver: WebDriver, resource_name: str) -> bool:
    driver.switch_to.default_content()
    return _visible_here(driver, resource_name, 0)


def _visible_here(driver: WebDriver, resource_name: str, depth: int) -> bool:
    try:
        if driver.execute_script(_OPEN_JS, resource_name):
            return True
    except WebDriverException:
        pass
    if depth >= 4:
        return False
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        if _visible_here(driver, resource_name, depth + 1):
            return True
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return False
    return False


def _select_only_week(driver: WebDriver, week: str) -> None:
    """Keep week `week` and clear the others.

    With Sélectionner tout checked, Power BI treats a click as an exclusion, so the
    slicer becomes "n'est pas 45". Select all has to be cleared before the week is checked.
    """
    label = FILTER_LABELS[WEEK_FILTER]
    try:
        _clear_filter(driver, WEEK_FILTER)
        _drop_select_all(driver, WEEK_FILTER)
        _check_filter_value(driver, WEEK_FILTER, week)
        if not _week_is_only(driver, week):
            _drop_select_all(driver, WEEK_FILTER)
            _check_filter_value(driver, WEEK_FILTER, week)
        WebDriverWait(driver, 20).until(lambda d: _week_is_only(d, week))
    except TimeoutException:
        raise RuntimeError(f"Could not select only week {week}. The week list excluded it instead.") from None
    except RuntimeError as exc:
        if "not listed" in str(exc).casefold() or "not available" in str(exc).casefold():
            raise RuntimeError(f"Week {week} disappeared from the weekly report during the export. Try again.") from None
        raise
    debug(f"{label}: selected only '{week}'")


def _drop_select_all(driver: WebDriver, filter_name: str) -> None:
    """Uncheck Sélectionner tout so the next click adds one value instead of removing it."""
    card = _expand_filter(driver, filter_name)
    row = _select_all_row(card)
    if row is None or not _row_checked(row):
        return
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", row)
    try:
        _click(row, "Select all")
    except RuntimeError:
        _js_click(driver, row, "Select all")
    WebDriverWait(driver, 10).until(
        lambda d: not _row_checked(_select_all_row(_filter_card(d, filter_name)))
    )


def _check_filter_value(driver: WebDriver, filter_name: str, value: str) -> None:
    label = FILTER_LABELS.get(filter_name, filter_name)
    card = _expand_filter(driver, filter_name)
    row = _value_row(card, value)
    if row is None:
        raise RuntimeError(f"Week {value} is not listed in {label}.")
    if _row_checked(row):
        return
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", row)
    try:
        _click(row, f"{value} in {label}")
    except RuntimeError:
        row = _value_row(_filter_card(driver, filter_name), value)
        if row is None:
            raise
        _js_click(driver, row, f"{value} in {label}")


def _week_is_only(driver: WebDriver, week: str) -> bool:
    card = _filter_card(driver, WEEK_FILTER)
    row = _value_row(card, week)
    if not _row_checked(row) or _filter_excludes(card, week):
        return False
    select_all = _select_all_row(card)
    return select_all is None or not _row_checked(select_all)


def _select_all_row(card: WebElement | None) -> WebElement | None:
    if card is None:
        return None
    try:
        for row in card.find_elements(By.CSS_SELECTOR, "div.slicerItemContainer"):
            labels = row.find_elements(By.CSS_SELECTOR, "span.slicerText")
            if labels and _is_select_all(labels[0].text.strip()):
                return row
    except StaleElementReferenceException:
        return None
    return None


def _filter_excludes(card: WebElement | None, value: str) -> bool:
    if card is None:
        return False
    try:
        text = _normalized(card.text).replace("'", "").replace("’", "")
    except StaleElementReferenceException:
        return False
    value_n = _normalized(value)
    return f"nest pas {value_n}" in text or f"is not {value_n}" in text


def _week_rows(driver: WebDriver) -> list[tuple[str, str, WebElement]]:
    return _filter_item_rows(driver, WEEK_FILTER)


def _wait_for_pdf(started: float) -> Path:
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if stop_requested():
            raise RuntimeError("Stopped")
        pending = list(DOWNLOADS.glob("*.crdownload")) + list(DOWNLOADS.glob("*.tmp"))
        fresh = [path for path in DOWNLOADS.glob("*.pdf") if path.stat().st_mtime >= started - 1]
        if fresh and not pending:
            return max(fresh, key=lambda path: path.stat().st_mtime)
        time.sleep(0.5)
    raise TimeoutError("The PDF did not arrive within 3 minutes of starting the export.")


def _select_only_filter_value(driver: WebDriver, filter_name: str, value: str, search: bool) -> None:
    """Clear this filter with its own eraser, then click `value` so it is the only check."""
    label = FILTER_LABELS.get(filter_name, filter_name)
    _clear_filter(driver, filter_name)
    card = _expand_filter(driver, filter_name)
    if search:
        _search_filter(card, max(value.split(), key=len))
    try:
        row = WebDriverWait(driver, 20).until(lambda d: _value_row(_filter_card(d, filter_name), value))
    except TimeoutException:
        if filter_name == MONTH_FILTER:
            raise RuntimeError(f"{month_label(value)} is not available in the report.") from None
        if filter_name == PROJECT_FILTER:
            raise RuntimeError(f"'{value}' is not listed in the Projet filter. Check the spelling on this resource.") from None
        hint = _similar_values(driver, filter_name, value) if search else []
        detail = f" Similar names: {', '.join(hint)}." if hint else ""
        raise RuntimeError(f"This name is not listed in the report. Check the spelling in Resources.{detail}") from None
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", row)
    try:
        _click(row, f"{value} in {label}")
    except RuntimeError:
        row = _value_row(_filter_card(driver, filter_name), value)
        if row is None:
            raise
        _js_click(driver, row, f"{value} in {label}")
    if search:
        _clear_search(_filter_card(driver, filter_name))
    try:
        WebDriverWait(driver, 20).until(lambda d: _clear_filter_button(_filter_card(d, filter_name)) is not None)
    except TimeoutException:
        raise RuntimeError(f"Could not select only {value} in {label}.") from None
    debug(f"{filter_name}: selected '{value}'")


def _add_filter_value(driver: WebDriver, filter_name: str, value: str) -> None:
    """Check one more value without clearing the ones already chosen."""
    label = FILTER_LABELS.get(filter_name, filter_name)
    card = _expand_filter(driver, filter_name)
    _search_filter(card, max(value.split(), key=len))
    try:
        row = WebDriverWait(driver, 20).until(lambda d: _value_row(_filter_card(d, filter_name), value))
    except TimeoutException:
        raise RuntimeError(f"'{value}' is not listed in the Projet filter. Check the spelling on this resource.") from None
    if not _row_checked(row):
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", row)
        try:
            _click(row, f"{value} in {label}")
        except RuntimeError:
            row = _value_row(_filter_card(driver, filter_name), value)
            if row is None:
                raise
            _js_click(driver, row, f"{value} in {label}")
    _clear_search(_filter_card(driver, filter_name))
    try:
        WebDriverWait(driver, 20).until(lambda d: _row_checked(_value_row(_filter_card(d, filter_name), value)))
    except TimeoutException:
        raise RuntimeError(f"Could not select {value} in {label}.") from None
    debug(f"{filter_name}: added '{value}'")


def _row_checked(row: WebElement | None) -> bool:
    if row is None:
        return False
    try:
        if (row.get_attribute("aria-checked") or "").lower() == "true":
            return True
        box = row.find_elements(By.CSS_SELECTOR, "[aria-checked='true']")
        return bool(box)
    except StaleElementReferenceException:
        return False


def _filter_item_rows(driver: WebDriver, filter_name: str) -> list[tuple[str, str, WebElement]]:
    try:
        card = _expand_filter(driver, filter_name)
        rows = []
        for row in card.find_elements(By.CSS_SELECTOR, "div.slicerItemContainer"):
            labels = row.find_elements(By.CSS_SELECTOR, "span.slicerText")
            if not labels:
                continue
            rows.append((labels[0].text.strip(), (row.get_attribute("aria-checked") or "").lower(), row))
        return rows
    except StaleElementReferenceException:
        return []


def _expand_filter(driver: WebDriver, filter_name: str) -> WebElement:
    card = _filter_card(driver, filter_name)
    if card.find_elements(By.CSS_SELECTOR, ".cardExpanded"):
        return card
    buttons = card.find_elements(
        By.CSS_SELECTOR,
        "button.collapse, button[aria-label$='Expand or collapse filter card'], button[aria-label$='Développer ou réduire la carte de filtre']",
    )
    if not buttons:
        raise RuntimeError(f"Could not open {FILTER_LABELS.get(filter_name, filter_name)}.")
    button = buttons[0]
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", button)
    _click(button, FILTER_LABELS.get(filter_name, filter_name))
    WebDriverWait(driver, 20).until(lambda d: _filter_card(d, filter_name).find_elements(By.CSS_SELECTOR, ".cardExpanded"))
    return _filter_card(driver, filter_name)


def _filter_card(driver: WebDriver, filter_name: str) -> WebElement:
    target = filter_name.casefold()
    try:
        for card in driver.find_elements(By.CSS_SELECTOR, "div.filterPaneModern div.card"):
            for label in card.find_elements(By.CSS_SELECTOR, ".cardHeader .textLabel"):
                if label.text.strip().casefold() == target:
                    return card
    except StaleElementReferenceException:
        return None
    return None


def _value_row(card: WebElement, value: str) -> WebElement | None:
    if card is None:
        return None
    try:
        target = _normalized(value)
        for row in card.find_elements(By.CSS_SELECTOR, "div.slicerItemContainer"):
            labels = row.find_elements(By.CSS_SELECTOR, "span.slicerText")
            if labels and _normalized(labels[0].text) == target:
                return row
    except StaleElementReferenceException:
        return None
    return None


def _normalized(text: str) -> str:
    """Case-, accent- and spacing-insensitive form, so 'Faycal  GUEROUALI' matches 'Fayçal Guerouali'."""
    decomposed = unicodedata.normalize("NFKD", text)
    return " ".join("".join(c for c in decomposed if not unicodedata.combining(c)).split()).casefold()


def _search_filter(card: WebElement, text: str) -> None:
    """Type `text` into the card's search box, which must be empty first or the search is wrong."""
    driver = card.parent
    box = _clear_search(card)
    if box is None:
        raise RuntimeError("This filter has no search box.")
    box.send_keys(text)
    WebDriverWait(driver, 5).until(lambda d: box.get_attribute("value") == text)


def _clear_search(card: WebElement | None) -> WebElement | None:
    """Empty the card's search box and confirm it is empty; returns the box (None if the card has none)."""
    boxes = card.find_elements(By.CSS_SELECTOR, "input.searchInput") if card is not None else []
    if not boxes:
        return None
    driver, box = card.parent, boxes[0]
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", box)
    _click(box, "the search field")
    for _ in range(3):
        current = box.get_attribute("value") or ""
        if not current:
            break
        box.send_keys(Keys.END, Keys.BACKSPACE * len(current))
    if box.get_attribute("value"):
        # Typing did not clear it; set the value the way the page's own input handler expects.
        driver.execute_script(
            "const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;"
            "set.call(arguments[0], ''); arguments[0].dispatchEvent(new Event('input', {bubbles: true}));",
            box,
        )
    WebDriverWait(driver, 5).until(lambda d: not box.get_attribute("value"))
    return box


def _similar_values(driver: WebDriver, filter_name: str, value: str, limit: int = 3) -> list[str]:
    """Names the filter does list for each word of `value`, closest first."""
    found: dict[str, str] = {}
    for word in sorted({w for w in value.split() if len(w) >= 3}, key=len, reverse=True):
        _search_filter(_expand_filter(driver, filter_name), word)
        time.sleep(1.5)
        for label in _filter_card(driver, filter_name).find_elements(By.CSS_SELECTOR, "div.slicerItemContainer span.slicerText"):
            text = label.text.strip()
            if text and not _is_select_all(text):
                found.setdefault(_normalized(text), text)
    _clear_search(_filter_card(driver, filter_name))
    close = get_close_matches(_normalized(value), list(found), n=limit, cutoff=0.4)
    return [found[key] for key in close] or list(found.values())[:limit]
