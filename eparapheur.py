"""Send one successful export's monthly and weekly PDFs to Ersal.

The site is only reachable from the Windows machine that runs this app.
Flow: sign in, new request with the monthly PDF as Compte Rendu d'Activité,
wait for that file in the inbox, fill the request, attach the weekly PDF,
then Actions → Envoyer pour validation.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import traceback
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from pypdf import PdfReader
from selenium import webdriver
from selenium.common.exceptions import (
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.selenium_manager import SeleniumManager

from paths import DATA, DOWNLOADS, EPARAPHEUR, EPARAPHEUR_PROFILE, SHOTS

ERSAL_URL = "https://ersal-prd.attijariwafa.net/navigator/"
DOCUMENT_TYPE = "Compte Rendu d'Activité"
PROJECT_CODE = "0"

_lock = threading.Lock()
_job = {"running": False, "entry_id": "", "run_id": "", "step": "", "error": "", "mode": "", "file": "", "files": [], "prefix": ""}
NOT_SIGNED = "Demande non signée encore."
_listener = None

_FIND_JS = """
const wanted = arguments[0];
const exact = arguments[1];
const norm = (value) => (value || "")
  .normalize("NFD").replace(/[\\u0300-\\u036f]/g, "")
  .replace(/\\s+/g, " ").trim().toLowerCase();
const target = norm(wanted);
const own = (node) => norm([...node.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join(" "));
const disabled = (node) => {
  let current = node;
  for (let i = 0; i < 4 && current; i += 1) {
    if (/disabled|dijitDisabled/i.test(String(current.className || ""))) return true;
    if (current.getAttribute && (current.hasAttribute("disabled") || current.getAttribute("aria-disabled") === "true")) return true;
    current = current.parentElement;
  }
  return false;
};
let best = null;
let bestScore = Infinity;
for (const node of document.querySelectorAll("button, a, [role='button'], .dijitButton, .dijitMenuItem, input[type='button'], input[type='submit'], span, div, td, label")) {
  const style = getComputedStyle(node);
  if (style.display === "none" || style.visibility === "hidden" || style.opacity === "0" || disabled(node)) continue;
  if (!node.getClientRects().length || node.offsetWidth < 2 || node.offsetHeight < 2) continue;
  let text = own(node);
  if (!text) text = norm(node.innerText || node.value || node.getAttribute("aria-label") || "");
  if (!text || text.length > 80) continue;
  const hit = exact ? text === target : text === target || text.includes(target);
  if (!hit) continue;
  const score = text.length * 1000 + node.offsetWidth * node.offsetHeight;
  if (score < bestScore) { best = node; bestScore = score; }
}
return best;
"""

_FIELD_JS = """
const wanted = arguments[0];
const norm = (value) => (value || "")
  .normalize("NFD").replace(/[\\u0300-\\u036f]/g, "")
  .replace(/[*＊✱∗﹡:：]/g, " ").replace(/\\s+/g, " ").trim().toLowerCase();
const target = norm(wanted);
const own = (node) => norm([...node.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join(" "));
const shown = (node) => {
  if (!node) return false;
  const style = getComputedStyle(node);
  if (style.display === "none" || style.visibility === "hidden" || style.opacity === "0") return false;
  return !!node.getClientRects().length && node.offsetWidth > 2 && node.offsetHeight > 2;
};
const textOf = (node) => own(node) || (node.children.length ? "" : norm(node.textContent));
const matches = (text) => text === target || text.startsWith(target) || text.endsWith(target) || text.includes(" " + target);
const controlIn = (root) => {
  if (!root || !root.querySelector) return null;
  const box = root.matches(".dijitComboBox, .dijitSelect, [role='combobox']")
    ? root
    : root.querySelector(".dijitComboBox, .dijitSelect, [role='combobox']");
  if (box && shown(box)) {
    return box.querySelector("input.dijitInputInner")
      || [...box.querySelectorAll("input, textarea")].find((el) => !el.classList.contains("dijitArrowButtonInner") && (el.getAttribute("type") || "text").toLowerCase() !== "hidden")
      || box;
  }
  const field = [...root.querySelectorAll("input, textarea, select")].find((el) => {
    const type = (el.getAttribute("type") || "").toLowerCase();
    return !["hidden", "file", "checkbox", "radio", "submit", "button"].includes(type) && shown(el);
  });
  return field || null;
};
const labels = [];
for (const node of document.querySelectorAll("label, span, td, div, legend")) {
  const text = textOf(node);
  if (!text || text.length > 80 || !matches(text) || !shown(node)) continue;
  if (node.closest("[role='columnheader'], thead, .gridxHeader, .dojoxGridHeader, .dijitGridHeader")) continue;
  labels.push(node);
}
const inDialog = labels.filter((node) => node.closest(".dijitDialog, [role='dialog']"));
if (inDialog.length) labels.splice(0, labels.length, ...inDialog);
labels.sort((a, b) => textOf(a).length - textOf(b).length);
for (const label of labels) {
  const owner = label.closest("label");
  if (owner && owner.htmlFor) {
    const linked = document.getElementById(owner.htmlFor);
    const box = linked && linked.closest ? linked.closest(".dijitComboBox, .dijitSelect, [role='combobox']") : null;
    const resolved = (box && controlIn(box)) || (linked && linked.matches && linked.matches("input, textarea, select") && shown(linked) ? linked : null);
    if (resolved) return resolved;
  }
  let node = label;
  for (let depth = 0; depth < 8 && node; depth += 1) {
    let sib = node.nextElementSibling;
    while (sib) {
      const found = controlIn(sib) || (sib.matches && sib.matches("input, textarea, select") && shown(sib) ? sib : null);
      if (found) return found;
      sib = sib.nextElementSibling;
    }
    node = node.parentElement;
  }
}
return null;
"""

_OPTIONS_JS = """
const seen = new Set();
const out = [];
const visibleMenu = (menu) => {
  const style = getComputedStyle(menu);
  return style.display !== "none" && style.visibility !== "hidden" && menu.getClientRects().length && menu.offsetHeight > 2;
};
const popups = [...document.querySelectorAll(".dijitPopup, .dijitMenuPopup")].filter(visibleMenu);
const menus = popups.length ? popups : [...document.querySelectorAll(".dijitComboBoxMenu, [role='listbox']")].filter(visibleMenu);
for (const menu of menus) {
  for (const node of menu.querySelectorAll(".dijitMenuItem, [role='option']")) {
    const style = getComputedStyle(node);
    if (style.display === "none" || style.visibility === "hidden" || !node.getClientRects().length) continue;
    const text = (node.innerText || "").replace(/\\s+/g, " ").trim();
    if (!text || text.length > 80 || seen.has(text)) continue;
    if (/retourne|element|boite de reception/i.test(text.normalize("NFD").replace(/[\\u0300-\\u036f]/g, ""))) continue;
    seen.add(text);
    out.push(text);
  }
}
return out;
"""


def form_settings() -> dict:
    data = _load()
    return {
        "username": data.get("username") or "",
        "password_set": bool(data.get("password")),
        "company": data.get("company") or "",
        "provider": data.get("provider") or "",
        "approver": data.get("approver") or "",
    }


def save_form(payload: dict) -> None:
    if not isinstance(payload, dict):
        raise ValueError("Eparapheur settings are required")
    data = _load()
    for key, limit in (("username", 120), ("company", 160), ("provider", 160), ("approver", 160)):
        if key not in payload:
            continue
        value = " ".join(str(payload.get(key) or "").split())
        if len(value) > limit:
            raise ValueError("That value is too long")
        data[key] = value
    if str(payload.get("password") or ""):
        password = str(payload.get("password"))
        if len(password) > 200:
            raise ValueError("Password is too long")
        data["password"] = password
    _save(data)


def status() -> dict:
    with _lock:
        job = dict(_job)
        job["files"] = list(_job.get("files") or [])
    job["sent"] = list(_load().get("sent") or {})
    return job


def start(entry_id: str, monthly: Path, weekly: Path, month_value: str, days: str, run_id: str = "", resource_name: str = "", on_log=None, resend: bool = False) -> None:
    """Start the send on a background thread. Raises ValueError when it cannot start.

    An export that was already sent is refused unless `resend` is set, which
    creates a second request on Ersal.
    """
    if not re.fullmatch(r"(0[1-9]|1[0-2])/\d{4}", month_value or ""):
        raise ValueError("This export has no month")
    if not days:
        raise ValueError("The monthly PDF has no Nombre de JH. Open it and check the total.")
    settings = _load()
    missing = []
    if not settings.get("username") or not settings.get("password"):
        missing.append("the Ersal username and password")
    if not (settings.get("company") or settings.get("provider")):
        missing.append("the company name or the provider name")
    if not settings.get("approver"):
        missing.append("the next approver")
    if missing:
        raise ValueError("Add " + " and ".join(missing) + " in Settings first")
    if not resend and entry_id in (settings.get("sent") or {}):
        raise ValueError("This export was already sent to Eparapheur")
    with _lock:
        if _job["running"]:
            raise ValueError("Ersal is already in use. Wait for it to finish.")
        _job.update(running=True, entry_id=entry_id, run_id=run_id, step="Starting", error="", mode="send", file="", files=[], prefix="")
        global _listener
        _listener = on_log
    threading.Thread(
        target=_run,
        name="eparapheur",
        args=(entry_id, monthly, weekly, month_value, days, settings, resource_name),
        daemon=True,
    ).start()


def start_signed(entry_id: str, monthly: Path, run_id: str = "", resource_name: str = "", on_log=None) -> None:
    """Open the Ersal request for this export and download the CRA when it is signed."""
    settings = _load()
    if not settings.get("username") or not settings.get("password"):
        raise ValueError("Add the Ersal username and password in Settings first")
    with _lock:
        if _job["running"]:
            raise ValueError("Ersal is already in use. Wait for it to finish.")
        _job.update(running=True, entry_id=entry_id, run_id=run_id, step="Starting", error="", mode="signed", file="", files=[], prefix="")
        global _listener
        _listener = on_log
    threading.Thread(
        target=_run_signed,
        name="signed-cra",
        args=(monthly, settings, resource_name),
        daemon=True,
    ).start()


def start_signed_many(items: list[tuple[Path, str]], run_id: str = "", on_log=None) -> None:
    """Download every signed CRA in one run, using a single Ersal session."""
    if not items:
        raise ValueError("This run has no successful export")
    settings = _load()
    if not settings.get("username") or not settings.get("password"):
        raise ValueError("Add the Ersal username and password in Settings first")
    with _lock:
        if _job["running"]:
            raise ValueError("Ersal is already in use. Wait for it to finish.")
        _job.update(running=True, entry_id="", run_id=run_id, step="Starting", error="", mode="signed-all", file="", files=[], prefix="")
        global _listener
        _listener = on_log
    threading.Thread(
        target=_run_signed_many,
        name="signed-cra-all",
        args=(items, settings),
        daemon=True,
    ).start()


def _run_signed_many(items: list[tuple[Path, str]], settings: dict) -> None:
    global _listener
    driver = None
    saved: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    inbox = DATA / "signed-tmp"
    total = len(items)
    try:
        inbox.mkdir(parents=True, exist_ok=True)
        for old in inbox.iterdir():
            if old.is_file():
                old.unlink()
        driver = _chrome(inbox)
        _step("Signing in")
        _login(driver, settings.get("username") or "", settings.get("password") or "")
        for index, (monthly, resource_name) in enumerate(items, start=1):
            who = resource_name or monthly.stem
            with _lock:
                _job["prefix"] = f"{index}/{total} · {who}"
            _emit(f"Signed CRA · {who} · Starting")
            try:
                path = fetch_signed(
                    driver,
                    monthly,
                    inbox,
                    username=settings.get("username") or "",
                    password=settings.get("password") or "",
                    sign_in=False,
                )
                saved.append(path)
                _emit(f"Signed CRA · {who} · Downloaded", "ok")
            except Exception as exc:
                message = _readable(exc)
                if message == NOT_SIGNED or message.startswith(NOT_SIGNED):
                    skipped.append(who)
                    _emit(f"Signed CRA · {who} · {NOT_SIGNED}", "error")
                    continue
                failed.append(f"{who}: {message}")
                _emit(f"Signed CRA · {who} · {message}", "error")
                if driver is not None:
                    _snap(driver)
    except Exception as exc:
        traceback.print_exc()
        failed.append(_readable(exc))
        if driver is not None:
            _snap(driver)
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        notes = []
        if skipped:
            notes.append(f"{NOT_SIGNED} {', '.join(skipped)}")
        notes.extend(failed)
        error = " ".join(notes)
        with _lock:
            _listener = None
            _job.update(running=False, run_id="", step="", error=error, file="", files=saved, prefix="")


def _run_signed(monthly: Path, settings: dict, resource_name: str) -> None:
    global _listener
    driver = None
    error = ""
    saved = ""
    who = resource_name or "this export"
    inbox = DATA / "signed-tmp"
    _emit(f"Signed CRA · {who} · Starting")
    try:
        inbox.mkdir(parents=True, exist_ok=True)
        for old in inbox.iterdir():
            if old.is_file():
                old.unlink()
        driver = _chrome(inbox)
        saved = fetch_signed(
            driver,
            monthly,
            inbox,
            username=settings.get("username") or "",
            password=settings.get("password") or "",
        )
        _emit(f"Signed CRA · {who} · Downloaded", "ok")
    except Exception as exc:
        traceback.print_exc()
        error = _readable(exc)
        if error == "The send to Eparapheur stopped unexpectedly.":
            error = "The signed CRA download stopped unexpectedly."
        _emit(f"Signed CRA · {who} · {error}", "error")
        if driver is not None:
            _snap(driver)
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        with _lock:
            _listener = None
            _job.update(running=False, run_id="", step="", error=error, file=saved)


def fetch_signed(driver: webdriver.Chrome, monthly: Path, inbox: Path, username: str, password: str, sign_in: bool = True) -> str:
    """Return the signed PDF path relative to the downloads folder."""
    if sign_in:
        _step("Signing in")
        _login(driver, username, password)
    _step("Looking up the request")
    _find_signed_row(driver, monthly.name)
    _step("Opening the request")
    _open_signed_demand(driver, monthly.name)
    _step("Downloading")
    before = {path.name for path in inbox.iterdir()}
    _download_signed_pdf(driver, monthly.name)
    downloaded = _wait_pdf(inbox, before)
    dest = monthly.with_name(f"{monthly.stem}_signe.pdf")
    if dest.exists():
        dest.unlink()
    shutil.move(str(downloaded), dest)
    return dest.relative_to(DOWNLOADS).as_posix()


def _needles(filename: str) -> tuple[str, str, list[str]]:
    """Full file stem, the month, and the longest words of the person's name."""
    stem = Path(filename).stem
    month = ""
    name = stem
    found = re.search(r"(\d{2})-(\d{4})$", stem)
    if found:
        month = _norm(f"{found.group(1)}-{found.group(2)}")
        name = stem[: found.start()]
    name = re.sub(r"^CRA[_\s-]*", "", name, flags=re.IGNORECASE)
    words = sorted((word for word in _norm(name).split() if len(word) >= 4), key=len, reverse=True)
    return _norm(stem), month, words[:3]


def _row_matches(row: str, stem: str, month: str, words: list[str]) -> bool:
    text = _norm(row)
    if stem and stem in text:
        return True
    if not month or month not in text:
        return False
    return any(word in text for word in words)


def _cra_description(filename: str) -> str:
    """The Descriptif stored on the Ersal request, for example CRA_10/2026."""
    found = re.search(r"(\d{2})-(\d{4})", Path(filename).stem)
    if not found:
        return ""
    return f"CRA_{found.group(1)}/{found.group(2)}"


def _explicit_unsigned(row: str) -> bool:
    text = _norm(row)
    return any(part in text for part in ("en cours", "abandon", "rejet", "non signee"))


def _signed_state(driver: webdriver.Chrome, filename: str) -> str:
    stem, month, words = _needles(filename)
    rows = [row for row in _grid_rows(driver) if _row_matches(row, stem, month, words)]
    if not rows:
        return ""
    if any("demande signee" in _norm(row) for row in rows):
        return "signed"
    if any(_explicit_unsigned(row) for row in rows):
        return "unsigned"
    return "found"


def _find_signed_row(driver: webdriver.Chrome, filename: str) -> None:
    description = _cra_description(filename)
    _step("Searching the list")
    _search_by_description(driver, description)
    deadline = time.time() + 25
    while time.time() < deadline:
        state = _signed_state(driver, filename)
        if state == "signed":
            return
        if state == "unsigned":
            raise RuntimeError(NOT_SIGNED)
        if state == "found":
            _open_named_document(driver, filename)
            if _page_has(driver, "demande signee"):
                return
            if _explicit_unsigned(_visible_text(driver)):
                raise RuntimeError(NOT_SIGNED)
            raise RuntimeError("Ersal opened the request but did not show Demande signée.")
        time.sleep(0.8)
    raise RuntimeError(f"This export has no request on Ersal. Chrome showed {_page_clue(driver)}")


def _search_by_description(driver: webdriver.Chrome, description: str) -> None:
    """Recherche des demandes, filtered by Descriptif de la demande."""
    try:
        _press(driver, "Recherche des demandes", timeout=8)
    except RuntimeError:
        _press(driver, "Recherche", timeout=6)
    time.sleep(1)
    if not description:
        return
    _select_description_criterion(driver)
    field = _search_value_box(driver)
    if field is None:
        raise RuntimeError(f"Could not type the Ersal search. Chrome showed {_page_clue(driver)}")
    _write(driver, field, description, require=True)
    try:
        field.send_keys(Keys.ENTER)
    except WebDriverException:
        pass
    _run_search(driver)
    time.sleep(2)


def _select_description_criterion(driver: webdriver.Chrome) -> None:
    if _criterion_is(driver, "descriptif de la demande"):
        return
    try:
        _choose(
            driver,
            "Recherche",
            lambda options: pick_choice(options, "Descriptif de la demande"),
            "Descriptif",
        )
        return
    except RuntimeError:
        pass
    try:
        _press(driver, "Date de création", timeout=4)
    except RuntimeError:
        _press(driver, "Recherche", timeout=4)
    time.sleep(0.4)
    _click(driver, "Descriptif de la demande", exact=True, timeout=5)


def _criterion_is(driver: webdriver.Chrome, label: str) -> bool:
    script = """
    const wanted = arguments[0];
    const norm = (value) => (value || "").normalize("NFD").replace(/[\\u0300-\\u036f]/g, "").replace(/\\s+/g, " ").trim().toLowerCase();
    const target = norm(wanted);
    for (const node of document.querySelectorAll("input")) {
      const box = node.getBoundingClientRect();
      if (box.width < 2 || box.height < 2) continue;
      if (norm(node.value) === target) return true;
    }
    return false;
    """
    driver.switch_to.default_content()
    try:
        if driver.execute_script(script, label):
            return True
    except WebDriverException:
        pass
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        driver.switch_to.default_content()
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        try:
            if driver.execute_script(script, label):
                return True
        except WebDriverException:
            continue
    driver.switch_to.default_content()
    return False


def _search_value_box(driver: webdriver.Chrome):
    script = """
    const norm = (value) => (value || "").normalize("NFD").replace(/[\\u0300-\\u036f]/g, "").replace(/\\s+/g, " ").trim().toLowerCase();
    const skip = /descriptif|date de creation|numero|initiateur|entite|type du document|phase|identifiant|information complementaire|contient|egal|commence/;
    const nodes = [...document.querySelectorAll("input")].filter((node) => {
      const box = node.getBoundingClientRect();
      if (box.width < 2 || box.height < 2) return false;
      const type = (node.type || "text").toLowerCase();
      return !["password", "hidden", "file", "checkbox", "radio"].includes(type);
    });
    const criterion = nodes.findIndex((node) => norm(node.value).includes("descriptif"));
    const rest = criterion >= 0 ? nodes.slice(criterion + 1) : nodes;
    return rest.find((node) => !skip.test(norm(node.value))) || null;
    """
    driver.switch_to.default_content()
    return _search_box_here(driver, script, 0)


def _run_search(driver: webdriver.Chrome) -> None:
    script = """
    const norm = (value) => (value || "").normalize("NFD").replace(/[\\u0300-\\u036f]/g, "").replace(/\\s+/g, " ").trim().toLowerCase();
    const nodes = [...document.querySelectorAll("button, .dijitButton, [role='button'], span, a")];
    return nodes.find((node) => {
      const box = node.getBoundingClientRect();
      if (box.width < 2 || box.height < 2) return false;
      const hint = norm((node.getAttribute("title") || "") + " " + (node.getAttribute("aria-label") || "") + " " + (node.className || ""));
      return hint.includes("recherch") || hint.includes("search");
    }) || null;
    """
    driver.switch_to.default_content()
    node = _search_box_here(driver, script, 0)
    if node is not None:
        try:
            node.click()
            return
        except WebDriverException:
            driver.execute_script("arguments[0].click()", node)
            return
    try:
        _click(driver, "Rechercher", exact=True, timeout=3)
    except RuntimeError:
        pass


def _open_named_document(driver: webdriver.Chrome, filename: str) -> None:
    node = _find_in_frames(driver, _PDF_JS, filename)
    if node is None:
        raise RuntimeError("Could not open the CRA on the Ersal search results")
    try:
        node.click()
    except WebDriverException:
        driver.execute_script("arguments[0].click()", node)
    deadline = time.time() + 15
    while time.time() < deadline:
        if _page_has(driver, "demande signee") or _page_has(driver, "version principale") or _page_has(driver, "documents complementaires"):
            return
        time.sleep(0.4)


def _scroll_list(driver: webdriver.Chrome) -> None:
    script = """
    const node = document.querySelector(".gridxVScroller, .gridxBody, .dojoxGridScrollbox");
    if (!node) return false;
    node.scrollTop = Math.min(node.scrollTop + node.clientHeight, node.scrollHeight);
    return true;
    """
    driver.switch_to.default_content()
    _run_in_frames(driver, script, 0)
    driver.switch_to.default_content()


def _run_in_frames(driver: webdriver.Chrome, script: str, depth: int) -> None:
    try:
        driver.execute_script(script)
    except WebDriverException:
        pass
    if depth >= 3:
        return
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        _run_in_frames(driver, script, depth + 1)
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return


def _next_page(driver: webdriver.Chrome) -> bool:
    for label in ("Page suivante", "Suivant", "Suivant >"):
        try:
            _click(driver, label, exact=True, timeout=1.2)
            return True
        except RuntimeError:
            continue
    return False


def _search_box(driver: webdriver.Chrome):
    script = """
    const nodes = [...document.querySelectorAll("input")];
    return nodes.find((node) => {
      const box = node.getBoundingClientRect();
      if (box.width < 2 || box.height < 2) return false;
      const type = (node.type || "").toLowerCase();
      if (type === "password" || type === "hidden" || type === "file" || type === "checkbox") return false;
      const id = node.id || "";
      const label = id && document.querySelector(`label[for="${id.replace(/"/g, "")}"]`);
      const hint = ((node.placeholder || "") + " " + (node.getAttribute("aria-label") || "") + " " + (node.title || "") + " " + (node.name || "") + " " + (label && label.innerText || "") + " " + (node.className || "")).toLowerCase();
      if (hint.includes("recherch") || hint.includes("search") || hint.includes("filtr") || type === "search") return true;
      return Boolean(node.closest(".dijitToolbar, .gridxBar, .ecmSearch, .searchPane"));
    }) || null;
    """
    driver.switch_to.default_content()
    return _search_box_here(driver, script, 0)


def _search_box_here(driver: webdriver.Chrome, script: str, depth: int):
    try:
        found = driver.execute_script(script)
    except WebDriverException:
        found = None
    if found is not None:
        return found
    if depth >= 3:
        return None
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found = _search_box_here(driver, script, depth + 1)
        if found is not None:
            return found
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return None
    return None


_ROWS_JS = """
const out = [];
const seen = new Set();
const norm = (value) => (value || "").normalize("NFD").replace(/[\\u0300-\\u036f]/g, "").replace(/\\s+/g, " ").trim().toLowerCase();
for (const row of document.querySelectorAll(".gridxRow, .dojoxGridRow, [rowid], [role='row'], tr")) {
  const box = row.getBoundingClientRect();
  if (box.width < 2 || box.height < 2) continue;
  const titles = [...row.querySelectorAll("[title]")].map((node) => node.getAttribute("title") || "").join(" ");
  const text = ((row.innerText || "") + " " + titles).replace(/\\s+/g, " ").trim();
  const folded = norm(text);
  if (!folded || folded.length < 3 || seen.has(folded)) continue;
  if (folded.includes("nom du document") && folded.includes("statut")) continue;
  seen.add(folded);
  out.push(text);
}
return out;
"""


def _grid_rows(driver: webdriver.Chrome) -> list[str]:
    driver.switch_to.default_content()
    found: list[str] = []
    _collect_rows(driver, found, 0)
    driver.switch_to.default_content()
    return found


def _collect_rows(driver: webdriver.Chrome, found: list[str], depth: int) -> None:
    try:
        rows = driver.execute_script(_ROWS_JS) or []
    except WebDriverException:
        rows = []
    for row in rows:
        if row not in found:
            found.append(row)
    if depth >= 3:
        return
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        _collect_rows(driver, found, depth + 1)
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return


_SIGNED_ROW_JS = """
const filename = arguments[0];
const fold = (value) => (value || "").normalize("NFD").replace(/[\\u0300-\\u036f]/g, "").replace(/[^a-z0-9]+/gi, " ").trim().toLowerCase();
const stem = fold(filename.replace(/\\.pdf$/i, ""));
const monthMatch = filename.match(/(\\d{2})-(\\d{4})/);
const month = monthMatch ? fold(monthMatch[1] + "-" + monthMatch[2]) : "";
const name = filename.replace(/\\.pdf$/i, "").replace(/_\\d{2}-\\d{4}$/, "").replace(/^CRA[_\\s-]*/i, "");
const words = fold(name).split(" ").filter((word) => word.length >= 4).sort((a, b) => b.length - a.length).slice(0, 3);
const blobOf = (row) => fold((row.innerText || "") + " " + [...row.querySelectorAll("[title]")].map((node) => node.getAttribute("title") || "").join(" "));
const matches = (text) => Boolean((stem && text.includes(stem)) || (month && text.includes(month) && words.some((word) => text.includes(word))));
let best = null;
let bestScore = Infinity;
for (const row of document.querySelectorAll(".gridxRow, .dojoxGridRow, [rowid], [role='row'], tr")) {
  const box = row.getBoundingClientRect();
  if (box.width < 2 || box.height < 2) continue;
  const text = blobOf(row);
  if (!matches(text) || !text.includes("demande signee")) continue;
  const cell = [...row.querySelectorAll("a, td, span, .gridxCell")].find((node) => matches(blobOf(node))) || row;
  if (text.length < bestScore) { best = cell; bestScore = text.length; }
}
return best;
"""

_PDF_JS = """
const filename = arguments[0];
const fold = (value) => (value || "").normalize("NFD").replace(/[\\u0300-\\u036f]/g, "").replace(/[^a-z0-9]+/gi, " ").trim().toLowerCase();
const stem = fold(filename.replace(/\\.pdf$/i, ""));
const monthMatch = filename.match(/(\\d{2})-(\\d{4})/);
const month = monthMatch ? fold(monthMatch[1] + "-" + monthMatch[2]) : "";
const name = filename.replace(/\\.pdf$/i, "").replace(/_\\d{2}-\\d{4}$/, "").replace(/^CRA[_\\s-]*/i, "");
const words = fold(name).split(" ").filter((word) => word.length >= 4).sort((a, b) => b.length - a.length).slice(0, 3);
const matches = (text) => Boolean((stem && text.includes(stem)) || (month && text.includes(month) && words.some((word) => text.includes(word))));
let best = null;
let bestScore = Infinity;
for (const row of document.querySelectorAll(".gridxRow, .dojoxGridRow, [rowid], [role='row'], tr")) {
  const box = row.getBoundingClientRect();
  if (box.width < 2 || box.height < 2) continue;
  const titles = [...row.querySelectorAll("[title]")].map((node) => node.getAttribute("title") || "").join(" ");
  const text = fold((row.innerText || "") + " " + titles);
  if (!matches(text) || text.includes("hebdo")) continue;
  if (text.length < bestScore) { best = row; bestScore = text.length; }
}
return best;
"""

_ACTION_DOWNLOAD_JS = """
const filename = arguments[0];
const norm = (value) => (value || "").normalize("NFD").replace(/[\\u0300-\\u036f]/g, "").replace(/\\s+/g, " ").trim().toLowerCase();
const wanted = norm(filename);
if (!window.dijit || !window.ecm || !window.ecm.model || !ecm.model.desktop) return false;
let done = false;
dijit.registry.forEach((widget) => {
  if (done || !widget || !widget.grid) return;
  const result = widget.getResultSet && widget.getResultSet();
  const items = (result && result.items) || [];
  const desktop = ecm.model.desktop;
  const handler = desktop.getActionsHandler && desktop.getActionsHandler();
  for (const item of items) {
    const name = norm(item && item.name);
    if (!name.includes(wanted) || name.includes("hebdo")) continue;
    if (handler && item.repository && typeof handler.actionDownload === "function") {
      handler.actionDownload(item.repository, [item], null, null, result);
      done = true;
      return;
    }
    if (typeof item.download === "function") {
      item.download();
      done = true;
      return;
    }
  }
});
return done;
"""


def _inside_demand(driver: webdriver.Chrome) -> bool:
    return any(_page_has(driver, marker) for marker in ("version principale", "documents complementaires", "matrice des validateurs", "ajout document"))


def _activate_row(driver: webdriver.Chrome, node) -> None:
    try:
        ActionChains(driver).move_to_element(node).double_click(node).perform()
    except WebDriverException:
        try:
            node.click()
        except WebDriverException:
            driver.execute_script("arguments[0].click()", node)
    driver.execute_script(
        """
        const row = arguments[0].closest(".gridxRow, .dojoxGridRow, [role='row'], tr") || arguments[0];
        const id = row.getAttribute("rowid");
        if (!id || !window.dijit) return;
        dijit.registry.forEach((widget) => {
          if (!widget || !widget.grid || !widget.grid.row || typeof widget.openItem !== "function") return;
          try {
            const item = widget.grid.row(id).item();
            if (item) widget.openItem(item);
          } catch (error) {}
        });
        """,
        node,
    )
    try:
        _click(driver, "Ouvrir", exact=True, timeout=2)
    except RuntimeError:
        pass


def _open_signed_demand(driver: webdriver.Chrome, filename: str) -> None:
    if _inside_demand(driver):
        return
    deadline = time.time() + 12
    node = None
    while time.time() < deadline and node is None:
        node = _find_in_frames(driver, _SIGNED_ROW_JS, filename) or _find_in_frames(driver, _PDF_JS, filename)
        if node is None:
            time.sleep(0.4)
    if node is not None:
        _activate_row(driver, node)
    opened = time.time() + 12
    while time.time() < opened:
        if _inside_demand(driver):
            return
        time.sleep(0.4)
    if _find_in_frames(driver, _PDF_JS, filename) is None and node is None:
        raise RuntimeError("The Ersal request did not open")


def _download_signed_pdf(driver: webdriver.Chrome, filename: str) -> None:
    node = _find_in_frames(driver, _PDF_JS, filename)
    if node is not None:
        try:
            ActionChains(driver).move_to_element(node).context_click(node).perform()
            time.sleep(0.5)
            _click(driver, "Télécharger", exact=True, timeout=4)
            time.sleep(0.6)
            try:
                _click(driver, "Télécharger", exact=True, timeout=2)
            except RuntimeError:
                pass
            return
        except RuntimeError:
            pass
    if _action_download(driver, filename):
        return
    raise RuntimeError("Could not download the signed CRA from Ersal.")


def _action_download(driver: webdriver.Chrome, filename: str) -> bool:
    driver.switch_to.default_content()
    return bool(_action_download_here(driver, filename, 0))


def _action_download_here(driver: webdriver.Chrome, filename: str, depth: int) -> bool:
    try:
        if driver.execute_script(_ACTION_DOWNLOAD_JS, filename):
            return True
    except WebDriverException:
        pass
    if depth >= 3:
        return False
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        if _action_download_here(driver, filename, depth + 1):
            return True
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return False
    return False


def _find_in_frames(driver: webdriver.Chrome, script: str, argument: str):
    driver.switch_to.default_content()
    return _find_in_frames_here(driver, script, argument, 0)


def _find_in_frames_here(driver: webdriver.Chrome, script: str, argument: str, depth: int):
    try:
        found = driver.execute_script(script, argument)
    except WebDriverException:
        found = None
    if found is not None:
        return found
    if depth >= 3:
        return None
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found = _find_in_frames_here(driver, script, argument, depth + 1)
        if found is not None:
            return found
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return None
    return None


def _wait_pdf(folder: Path, before: set[str]) -> Path:
    deadline = time.time() + 40
    while time.time() < deadline:
        fresh = [path for path in folder.iterdir() if path.is_file() and path.name not in before and path.suffix.casefold() == ".pdf"]
        partial = [path for path in folder.iterdir() if path.suffix.casefold() == ".crdownload"]
        if fresh and not partial:
            return max(fresh, key=lambda path: path.stat().st_mtime)
        time.sleep(0.4)
    raise RuntimeError("Ersal did not start the signed CRA download.")


def billable_days(path: Path) -> str:
    """The Nombre de JH printed on the first page of a monthly PDF."""
    try:
        text = PdfReader(str(path)).pages[0].extract_text() or ""
    except Exception:
        return ""
    lines = [line.strip() for line in text.splitlines()]
    for index, line in enumerate(lines):
        if line.replace(":", "").strip().casefold() == "nombre de jh" and index + 1 < len(lines) and lines[index + 1]:
            return lines[index + 1].strip()
    match = re.search(r"Nombre de JH\s*[:\s]\s*([0-9]+(?:[.,][0-9]+)?)", text, re.IGNORECASE)
    return match.group(1) if match else ""


def pick_choice(options: list[str], wanted: str) -> str | None:
    target = _norm(wanted)
    exact = [option for option in options if _norm(option) == target]
    if exact:
        return exact[0]
    partial = [option for option in options if target and _has(_norm(option), target)]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        raise RuntimeError(
            f"Several choices match “{wanted}”: {', '.join(partial[:6])}. Type the full name in Settings."
        )
    return None


def _run(entry_id: str, monthly: Path, weekly: Path, month_value: str, days: str, settings: dict, resource_name: str) -> None:
    driver = None
    error = ""
    who = resource_name or "this export"
    _emit(f"Eparapheur · {who} · Starting")
    try:
        driver = _chrome()
        transfer(
            driver,
            username=settings.get("username") or "",
            password=settings.get("password") or "",
            monthly=monthly,
            weekly=weekly,
            month_value=month_value,
            days=days,
            company=(settings.get("company") or settings.get("provider") or ""),
            provider=(settings.get("provider") or settings.get("company") or ""),
            approver=settings.get("approver") or "",
        )
        data = _load()
        sent = dict(data.get("sent") or {})
        sent[entry_id] = datetime.now(timezone.utc).isoformat()
        data["sent"] = sent
        _save(data)
        _emit(f"Eparapheur · {who} · Sent to Ersal", "ok")
    except Exception as exc:
        traceback.print_exc()
        error = _readable(exc)
        _emit(f"Eparapheur · {who} · {error}", "error")
        if driver is not None:
            _snap(driver)
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        with _lock:
            global _listener
            _listener = None
            _job.update(running=False, run_id="", step="", error=error)


def transfer(
    driver: webdriver.Chrome,
    *,
    username: str,
    password: str,
    monthly: Path,
    weekly: Path,
    month_value: str,
    days: str,
    company: str,
    provider: str,
    approver: str,
) -> None:
    description = f"CRA_{month_value}"
    _step("Signing in")
    _login(driver, username, password)
    _step("New request")
    _open_new_request(driver)
    _step("Monthly PDF")
    _upload(driver, monthly)
    _step("Document type")
    _choose(driver, "Type du document", lambda options: pick_choice(options, DOCUMENT_TYPE), "Compte Rendu")
    _fill_if_present(driver, "Titre du document", description)
    _fill_if_present(driver, "Descriptif de la demande", description)
    _step("Saving")
    _click(driver, "Ajouter", exact=True)
    _wait_dialog_closed(driver)
    _step("Waiting 30s")
    time.sleep(30)
    _step("Refreshing the list")
    _wait_for_row(driver, monthly.name)
    _step("Opening")
    _open_row(driver, monthly.name)
    _step("Filling the form")
    _type_into(driver, ("Raison Sociale Fournisseur", "Raison sociale"), company, timeout=90)
    _type_into(driver, ("Nom commerciale prestataire", "Nom commercial prestataire", "Nom du prestataire"), provider)
    _type_into(driver, ("Nombre de jours travaillés", "Nombre de jours travailles"), days)
    _type_into(driver, ("Descriptif de la demande",), description)
    _set_project_code(driver)
    _type_into(driver, ("Période de prestation", "Periode de prestation"), month_value)
    _choose(driver, "Validateur suivant", lambda options: pick_choice(options, approver), approver)
    _step("Weekly PDF")
    _click(driver, "Ajout complément")
    _upload(driver, weekly)
    _fill_if_present(driver, "Titre du document", weekly.stem)
    _click(driver, "Ajouter", exact=True)
    _wait_back(driver, weekly.name)
    _step("Sending")
    _click(driver, "Actions", exact=True)
    time.sleep(0.4)
    _click(driver, "Envoyer pour validation")
    _confirm(driver)
    _wait_sent(driver)


def _open(driver: webdriver.Chrome, url: str) -> None:
    """Open the page. Ersal keeps loading scripts after the form is already usable."""
    try:
        driver.get(url)
    except TimeoutException:
        print("eparapheur: the page is still loading; continuing", flush=True)


def _emit(text: str, level: str = "step") -> None:
    """One run-log line. A step also renames the button, without logging twice."""
    if level == "step":
        _remember(text.rsplit(" · ", 1)[-1])
    else:
        print(f"eparapheur: {text}", flush=True)
    _notify(text, level)


def _step(text: str) -> None:
    with _lock:
        prefix = _job.get("prefix") or ""
    shown = f"{prefix} · {text}" if prefix else text
    print(f"eparapheur: {shown}", flush=True)
    _remember(shown)
    _notify(shown, "step")


def _remember(text: str) -> None:
    with _lock:
        _job["step"] = text


def _notify(text: str, level: str) -> None:
    with _lock:
        callback = _listener
    if callback is None:
        return
    try:
        callback(text, level)
    except Exception:
        traceback.print_exc()


def _login(driver: webdriver.Chrome, username: str, password: str) -> None:
    _open(driver, ERSAL_URL)
    deadline = time.time() + 90
    while time.time() < deadline:
        if _page_has(driver, "nouvelle demande") or _page_has(driver, "mes demandes"):
            return
        if _password_field(driver) is not None or _page_has(driver, "mot de passe") or _page_has(driver, "se connecter"):
            break
        time.sleep(0.4)
    else:
        raise RuntimeError(f"The Ersal sign-in page did not open. Chrome showed {_page_clue(driver)}")
    field = _find_field(driver, "Nom d'utilisateur") or _first_text_input(driver)
    secret = _find_field(driver, "Mot de passe") or _password_field(driver)
    if field is None or secret is None:
        raise RuntimeError("Could not find the Ersal username or password field")
    # The sign-in box takes the short name, as in f.guerouali, not the mail address.
    login_name = username.split("@", 1)[0].strip() if "@" in username else username.strip()
    _step(f"Signing in as {login_name}")
    _write(driver, field, login_name, require=True)
    _write(driver, secret, password, require=True)
    _submit_login(driver, secret)
    deadline = time.time() + 40
    while time.time() < deadline:
        if _page_has(driver, "nouvelle demande") or _page_has(driver, "mes demandes"):
            return
        if _rejected(driver):
            raise RuntimeError("Ersal did not accept the username or password. Check them in Settings.")
        time.sleep(0.4)
    try:
        still_empty = not (secret.get_attribute("value") or "").strip()
    except WebDriverException:
        still_empty = False
    if still_empty:
        raise RuntimeError("The Ersal password field stayed empty. Check the password in Settings.")
    raise RuntimeError(f"Ersal stayed on the sign-in page. Chrome showed {_page_clue(driver)}")


def _rejected(driver: webdriver.Chrome) -> bool:
    text = _norm(_visible_text(driver))
    return any(part in text for part in ("incorrect", "echec", "refus"))


def _submit_login(driver: webdriver.Chrome, secret) -> None:
    """Se connecter stays grey until the password is really in the box."""
    driver.execute_script(
        """
        const secret = arguments[0];
        const form = secret.form;
        const norm = (value) => (value || "")
          .normalize("NFD").replace(/[\\u0300-\\u036f]/g, "")
          .replace(/\\s+/g, " ").trim().toLowerCase();
        for (const node of document.querySelectorAll("button, input[type='submit'], a, span")) {
          const text = norm(node.value || node.innerText || "");
          if (text !== "se connecter") continue;
          node.disabled = false;
          node.removeAttribute("disabled");
          node.setAttribute("aria-disabled", "false");
        }
        try {
          if (form && typeof form.requestSubmit === "function") form.requestSubmit();
          else if (form) form.submit();
        } catch (error) {}
        """,
        secret,
    )
    try:
        _click(driver, "Se connecter", exact=True, timeout=3)
    except RuntimeError:
        try:
            secret.send_keys(Keys.ENTER)
        except WebDriverException:
            pass


def _open_new_request(driver: webdriver.Chrome) -> None:
    """The file field exists only inside the form opened by Ajouter Nouvelle Demande."""
    deadline = time.time() + 25
    while time.time() < deadline:
        if _add_form_open(driver):
            return
        try:
            _press(driver, "Ajouter Nouvelle Demande", exact=True, timeout=4)
        except RuntimeError:
            try:
                _press(driver, "nouvelle demande", timeout=4)
            except RuntimeError:
                pass
        time.sleep(0.6)
    raise RuntimeError(f"The new request form did not open. Chrome showed {_page_clue(driver)}")


def _add_form_open(driver: webdriver.Chrome) -> bool:
    # "Type du document" is also a column on the inbox, so it does not mean the form is open.
    return (
        _page_has(driver, "nom de fichier")
        or _page_has(driver, "choisir des fichiers")
        or _page_has(driver, "titre du document")
    )


def _press(driver: webdriver.Chrome, text: str, exact: bool = False, timeout: float = 20) -> None:
    """Dojo toolbar buttons ignore a plain click on the label."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        node = _find(driver, text, exact)
        if node is not None and not _disabled(driver, node):
            try:
                button = driver.execute_script(
                    """
                    const node = arguments[0];
                    const button = node.closest(".dijitButton, .dijitDropDownButton, button, a, [role='button']") || node;
                    button.scrollIntoView({block: "center", inline: "nearest"});
                    return button;
                    """,
                    node,
                )
                try:
                    button.click()
                except WebDriverException:
                    driver.execute_script("arguments[0].click()", button)
                return
            except StaleElementReferenceException:
                pass
            except WebDriverException:
                pass
        time.sleep(0.3)
    raise RuntimeError(f"Could not find “{text}” on Ersal")


def _upload(driver: webdriver.Chrome, path: Path) -> None:
    target = _file_input(driver)
    if target is None:
        raise RuntimeError(f"The Ersal file field did not open. Chrome showed {_page_clue(driver)}")
    driver.execute_script(
        """
        arguments[0].style.setProperty('display', 'block', 'important');
        arguments[0].style.setProperty('visibility', 'visible', 'important');
        arguments[0].style.setProperty('opacity', '1', 'important');
        arguments[0].style.setProperty('height', '40px', 'important');
        arguments[0].style.setProperty('width', '240px', 'important');
        arguments[0].style.setProperty('position', 'fixed', 'important');
        arguments[0].style.setProperty('z-index', '2147483647', 'important');
        """,
        target,
    )
    file_path = str(path.resolve())
    try:
        target.send_keys(file_path)
    except WebDriverException:
        target.send_keys(file_path)


def _choose(driver: webdriver.Chrome, label: str, pick, hint: str) -> None:
    deadline = time.time() + 20
    field = None
    while time.time() < deadline:
        field = _find_field(driver, label)
        if field is not None:
            break
        time.sleep(0.4)
    if field is None:
        raise RuntimeError(f"Could not find {label} on the Ersal form. Chrome showed {_page_clue(driver)}")
    _open_arrow(driver, field)
    options = []
    opened = time.time() + 3
    while time.time() < opened:
        options = _options(driver, field)
        if pick(options) if options else None:
            break
        time.sleep(0.2)
    chosen = pick(options) if options else None
    if chosen is None and hint:
        field = _find_field(driver, label)
        if field is None:
            raise RuntimeError(f"Could not find {label} on the Ersal form")
        _write(driver, field, hint)
        try:
            field.send_keys(Keys.ARROW_DOWN)
        except WebDriverException:
            pass
        time.sleep(0.6)
        options = _options(driver, field)
        chosen = pick(options) if options else None
    if not chosen:
        sample = ", ".join(options[:8]) or "the list was empty"
        raise RuntimeError(f"Could not choose {label}. Seen: {sample}")
    _click_option(driver, chosen, field)


def _set_project_code(driver: webdriver.Chrome) -> None:
    try:
        _choose(driver, "Code projet", lambda options: pick_choice(options, PROJECT_CODE), PROJECT_CODE)
    except RuntimeError:
        _type_into(driver, ("Code projet",), PROJECT_CODE)


def _type_into(driver: webdriver.Chrome, labels: tuple[str, ...], value: str, timeout: float = 20) -> None:
    # The opened request can take a while to show its form, so keep looking instead of checking once.
    deadline = time.time() + timeout
    while True:
        for label in labels:
            field = _find_field(driver, label)
            if field is not None:
                _write(driver, field, value)
                return
        if time.time() >= deadline:
            break
        time.sleep(0.5)
    raise RuntimeError(f"Could not find {labels[0]} on the Ersal form. Chrome showed {_page_clue(driver)}")


def _fill_if_present(driver: webdriver.Chrome, label: str, value: str) -> None:
    field = _find_field(driver, label)
    if field is None:
        return
    if (field.get_attribute("value") or "").strip():
        return
    _write(driver, field, value)


def _write(driver: webdriver.Chrome, field, value: str, require: bool = False) -> None:
    """Type into a field, then check the value stayed. A greyed-out button means it did not."""
    driver.execute_script("arguments[0].scrollIntoView({block:'center', inline:'nearest'}); arguments[0].focus();", field)
    try:
        field.click()
    except WebDriverException:
        pass
    try:
        field.clear()
    except WebDriverException:
        _set_input_value(driver, field, "")
    try:
        field.send_keys(value)
    except WebDriverException:
        pass
    if (field.get_attribute("value") or "") != value:
        _set_input_value(driver, field, value)
    if (field.get_attribute("value") or "") != value:
        for character in value:
            try:
                field.send_keys(character)
            except WebDriverException:
                break
    if (field.get_attribute("value") or "") != value:
        _set_input_value(driver, field, value)
    _fire_input(driver, field)
    if require and (field.get_attribute("value") or "") != value:
        kind = "password" if (field.get_attribute("type") or "").lower() == "password" else "sign-in"
        raise RuntimeError(f"Could not type into the Ersal {kind} field")


def _set_input_value(driver: webdriver.Chrome, field, value: str) -> None:
    driver.execute_script(
        """
        const el = arguments[0];
        const value = arguments[1];
        const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const desc = Object.getOwnPropertyDescriptor(proto, "value");
        if (desc && desc.set) desc.set.call(el, value);
        else el.value = value;
        """,
        field,
        value,
    )


def _fire_input(driver: webdriver.Chrome, field) -> None:
    driver.execute_script(
        """
        const el = arguments[0];
        const value = el.value;
        const box = el.closest("[widgetid], .dijitTextBox, .dijitValidationTextBox") || el;
        const id = box.getAttribute("widgetid") || box.id || el.id;
        const widget = window.dijit && dijit.byId
          ? (dijit.byId(id) || dijit.byId(el.id) || (dijit.getEnclosingWidget && dijit.getEnclosingWidget(el)))
          : null;
        if (widget && typeof widget.set === "function") {
          widget.set("value", value);
          if (Object.prototype.hasOwnProperty.call(widget, "displayedValue")) widget.set("displayedValue", value);
        }
        el.dispatchEvent(new Event("input", {bubbles: true}));
        el.dispatchEvent(new Event("change", {bubbles: true}));
        el.dispatchEvent(new KeyboardEvent("keyup", {bubbles: true}));
        el.blur();
        """,
        field,
    )


def _open_arrow(driver: webdriver.Chrome, field) -> None:
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center', inline:'nearest'})", field)
    except WebDriverException:
        pass
    arrow = driver.execute_script(
        """
        const field = arguments[0];
        const box = field.closest(".dijitComboBox, .dijitSelect, .dijitValidationTextBox, .dijitTextBox") || field.parentElement;
        return box ? box.querySelector(".dijitArrowButton, .dijitDownArrowButton") : null;
        """,
        field,
    )
    if arrow is not None:
        try:
            arrow.click()
            return
        except WebDriverException:
            driver.execute_script("arguments[0].click()", arrow)
            return
    try:
        field.click()
    except WebDriverException:
        driver.execute_script("arguments[0].click()", field)


def _options(driver: webdriver.Chrome, field=None) -> list[str]:
    popup_id = ""
    if field is not None:
        try:
            popup_id = driver.execute_script(
                """
                const field = arguments[0];
                const box = field.closest(".dijitComboBox, .dijitSelect") || field;
                const owns = field.getAttribute("aria-owns") || field.getAttribute("aria-controls")
                  || box.getAttribute("aria-owns") || "";
                if (owns) return owns;
                const id = box.getAttribute("widgetid") || box.id || field.id || "";
                return id ? id + "_popup" : "";
                """,
                field,
            ) or ""
        except WebDriverException:
            popup_id = ""
    found: list[str] = []
    driver.switch_to.default_content()
    if popup_id:
        _collect_popup(driver, popup_id, found, 0)
    else:
        _collect_options(driver, found, 0)
    driver.switch_to.default_content()
    unique = []
    for option in found:
        if option not in unique:
            unique.append(option)
    return unique


_POPUP_ITEMS_JS = """
const popup = document.getElementById(arguments[0]);
if (!popup) return [];
const style = getComputedStyle(popup);
if (style.display === "none" || style.visibility === "hidden" || !popup.getClientRects().length || popup.offsetHeight < 2) return [];
const seen = new Set();
const out = [];
for (const node of popup.querySelectorAll(".dijitMenuItem, [role='option']")) {
  const itemStyle = getComputedStyle(node);
  if (itemStyle.display === "none" || itemStyle.visibility === "hidden") continue;
  const label = node.querySelector(".dijitMenuItemLabel");
  const text = ((label && label.innerText) || node.innerText || node.getAttribute("aria-label") || "").replace(/\\s+/g, " ").trim();
  if (!text || text.length > 80 || seen.has(text)) continue;
  if (/retourne|element|boite de reception/i.test(text.normalize("NFD").replace(/[\\u0300-\\u036f]/g, ""))) continue;
  seen.add(text);
  out.push(text);
}
return out;
"""


def _collect_popup(driver: webdriver.Chrome, popup_id: str, found: list[str], depth: int) -> None:
    try:
        found.extend(driver.execute_script(_POPUP_ITEMS_JS, popup_id) or [])
    except WebDriverException:
        pass
    if found or depth >= 3:
        return
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        _collect_popup(driver, popup_id, found, depth + 1)
        if found:
            return
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return


def _collect_options(driver: webdriver.Chrome, found: list[str], depth: int) -> None:
    try:
        found.extend(driver.execute_script(_OPTIONS_JS) or [])
    except WebDriverException:
        pass
    if depth >= 3:
        return
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        _collect_options(driver, found, depth + 1)
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return


def _click_option(driver: webdriver.Chrome, text: str, field=None) -> None:
    script = """
    const wanted = arguments[0];
    const norm = (value) => (value || "").replace(/\\s+/g, " ").trim().toLowerCase();
    const target = norm(wanted);
    const visibleMenu = (menu) => menu.getClientRects().length && menu.offsetHeight > 2;
    const popups = [...document.querySelectorAll(".dijitPopup, .dijitMenuPopup")].filter(visibleMenu);
    const menus = popups.length ? popups : [...document.querySelectorAll(".dijitComboBoxMenu, [role='listbox']")].filter(visibleMenu);
    for (const menu of menus) {
      for (const node of menu.querySelectorAll(".dijitMenuItem, [role='option']")) {
        if (!node.getClientRects().length) continue;
        if (norm(node.innerText) === target) return node;
      }
    }
    return null;
    """
    popup_id = ""
    if field is not None:
        try:
            popup_id = driver.execute_script(
                """
                const field = arguments[0];
                const box = field.closest(".dijitComboBox, .dijitSelect") || field;
                const owns = field.getAttribute("aria-owns") || field.getAttribute("aria-controls")
                  || box.getAttribute("aria-owns") || "";
                if (owns) return owns;
                const id = box.getAttribute("widgetid") || box.id || field.id || "";
                return id ? id + "_popup" : "";
                """,
                field,
            ) or ""
        except WebDriverException:
            popup_id = ""
    driver.switch_to.default_content()
    node = _find_popup_node(driver, popup_id, text, 0) if popup_id else None
    if node is None:
        driver.switch_to.default_content()
        node = _find_option(driver, script, text, 0)
    if node is None:
        raise RuntimeError(f"The choice “{text}” disappeared from the list")
    try:
        node.click()
    except WebDriverException:
        driver.execute_script("arguments[0].click()", node)


def _find_popup_node(driver: webdriver.Chrome, popup_id: str, text: str, depth: int):
    script = """
    const popup = document.getElementById(arguments[0]);
    const wanted = (arguments[1] || "").replace(/\\s+/g, " ").trim().toLowerCase();
    if (!popup) return null;
    const norm = (value) => (value || "").replace(/\\s+/g, " ").trim().toLowerCase();
    for (const node of popup.querySelectorAll(".dijitMenuItem, [role='option']")) {
      const label = node.querySelector(".dijitMenuItemLabel");
      if (norm((label && label.innerText) || node.innerText) === wanted) return node;
    }
    return null;
    """
    try:
        found = driver.execute_script(script, popup_id, text)
    except WebDriverException:
        found = None
    if found is not None:
        return found
    if depth >= 3:
        return None
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found = _find_popup_node(driver, popup_id, text, depth + 1)
        if found is not None:
            return found
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return None
    return None


def _find_option(driver: webdriver.Chrome, script: str, text: str, depth: int):
    try:
        found = driver.execute_script(script, text)
    except WebDriverException:
        found = None
    if found is not None:
        return found
    if depth >= 3:
        return None
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found = _find_option(driver, script, text, depth + 1)
        if found is not None:
            return found
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return None
    return None


def _wait_for_row(driver: webdriver.Chrome, filename: str) -> None:
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            _click(driver, "Réinitialiser", exact=True, timeout=2)
        except RuntimeError:
            try:
                _click(driver, "Réinitialiser", timeout=2)
            except RuntimeError:
                pass
        time.sleep(2)
        if _row_visible(driver, filename):
            return
        time.sleep(3)
    raise RuntimeError("The monthly PDF did not appear in the Ersal inbox")


def _open_row(driver: webdriver.Chrome, filename: str) -> None:
    needle = Path(filename).stem
    script = """
    const wanted = arguments[0];
    const norm = (value) => (value || "")
      .normalize("NFD").replace(/[\\u0300-\\u036f]/g, "")
      .replace(/\\s+/g, " ").trim().toLowerCase();
    const target = norm(wanted);
    let best = null;
    let bestScore = Infinity;
    for (const node of document.querySelectorAll("a, td, span")) {
      if (!node.getClientRects().length) continue;
      const text = norm(node.innerText || node.getAttribute("title") || "");
      if (!text.includes(target) || text.length > 180) continue;
      const score = text.length;
      if (score < bestScore) { best = node; bestScore = score; }
    }
    return best;
    """
    deadline = time.time() + 20
    while time.time() < deadline:
        driver.switch_to.default_content()
        node = driver.execute_script(script, needle)
        if node is None:
            frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
            for frame in frames:
                driver.switch_to.default_content()
                try:
                    driver.switch_to.frame(frame)
                except WebDriverException:
                    continue
                node = driver.execute_script(script, needle)
                if node is not None:
                    break
        if node is not None:
            try:
                node.click()
            except WebDriverException:
                driver.execute_script("arguments[0].click()", node)
            break
        time.sleep(0.4)
    else:
        raise RuntimeError("Could not open the monthly PDF in the Ersal inbox")
    deadline = time.time() + 30
    while time.time() < deadline:
        if _page_has(driver, "Ajout complément") or _page_has(driver, "Nombre de jours") or _page_has(driver, "Validation Initiateur"):
            return
        time.sleep(0.4)
    raise RuntimeError("The Ersal request did not open")


def _wait_dialog_closed(driver: webdriver.Chrome) -> None:
    deadline = time.time() + 90
    while time.time() < deadline:
        error = _error_text(driver)
        if error:
            raise RuntimeError(error)
        if not _page_has(driver, "ajouter un document"):
            return
        time.sleep(0.5)
    raise RuntimeError("The Ersal form stayed open after Add")


def _wait_back(driver: webdriver.Chrome, filename: str) -> None:
    deadline = time.time() + 90
    while time.time() < deadline:
        error = _error_text(driver)
        if error:
            raise RuntimeError(error)
        closed = not _page_has(driver, "ajouter un document")
        if closed and (_page_has(driver, "Ajout complément") or _page_has(driver, filename)):
            return
        time.sleep(0.5)
    raise RuntimeError("Ersal did not return to the request after the weekly PDF")


def _confirm(driver: webdriver.Chrome) -> None:
    deadline = time.time() + 6
    while time.time() < deadline:
        text = _norm(_visible_text(driver))
        if any(word in text for word in ("confirmer", "etes vous sur", "voulez vous")):
            for label in ("Oui", "OK", "Valider"):
                try:
                    _click(driver, label, exact=True, timeout=1)
                    return
                except RuntimeError:
                    continue
        time.sleep(0.3)


def _wait_sent(driver: webdriver.Chrome) -> None:
    deadline = time.time() + 25
    while time.time() < deadline:
        error = _error_text(driver)
        if error:
            raise RuntimeError(error)
        text = _norm(_visible_text(driver))
        if "envoy" in text and "envoyer pour validation" not in text:
            return
        if "mes demandes" in text and "validation initiateur" not in text:
            return
        time.sleep(0.5)
    raise RuntimeError("Ersal did not confirm that the request was sent")


def _click(driver: webdriver.Chrome, text: str, exact: bool = False, timeout: float = 20) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        node = _find(driver, text, exact)
        if node is not None and not _disabled(driver, node):
            try:
                driver.execute_script("arguments[0].scrollIntoView({block:'center', inline:'nearest'})", node)
                node.click()
                return
            except StaleElementReferenceException:
                pass
            except WebDriverException:
                try:
                    driver.execute_script("arguments[0].click()", node)
                    return
                except WebDriverException:
                    pass
        time.sleep(0.3)
    raise RuntimeError(f"Could not find “{text}” on Ersal")


def _disabled(driver: webdriver.Chrome, node) -> bool:
    try:
        return bool(driver.execute_script(
            """
            let node = arguments[0];
            for (let i = 0; i < 4 && node; i += 1) {
              const cls = String(node.className || "");
              if (/disabled|dijitDisabled/i.test(cls)) return true;
              if (node.getAttribute && (node.hasAttribute("disabled") || node.getAttribute("aria-disabled") === "true")) return true;
              node = node.parentElement;
            }
            return false;
            """,
            node,
        ))
    except WebDriverException:
        return False


def _find(driver: webdriver.Chrome, text: str, exact: bool):
    driver.switch_to.default_content()
    found = driver.execute_script(_FIND_JS, text, exact)
    if found is not None:
        return found
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        driver.switch_to.default_content()
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found = driver.execute_script(_FIND_JS, text, exact)
        if found is not None:
            return found
    driver.switch_to.default_content()
    return None


def _find_field(driver: webdriver.Chrome, label: str):
    driver.switch_to.default_content()
    return _find_field_here(driver, label, 0)


def _find_field_here(driver: webdriver.Chrome, label: str, depth: int):
    try:
        found = driver.execute_script(_FIELD_JS, label)
    except WebDriverException:
        found = None
    if found is not None:
        return found
    if depth >= 3:
        return None
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found = _find_field_here(driver, label, depth + 1)
        if found is not None:
            return found
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
    return None


def _file_input(driver: webdriver.Chrome):
    deadline = time.time() + 20
    while time.time() < deadline:
        driver.switch_to.default_content()
        found = _file_input_here(driver, 0)
        if found is not None:
            return found
        time.sleep(0.3)
    driver.switch_to.default_content()
    return None


def _file_input_here(driver: webdriver.Chrome, depth: int):
    inputs = driver.find_elements(By.CSS_SELECTOR, "input[type='file']")
    if inputs:
        return inputs[-1]
    if depth >= 3:
        return None
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found = _file_input_here(driver, depth + 1)
        if found is not None:
            return found
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return None
    return None


def _shown(element) -> bool:
    try:
        return element.is_displayed()
    except WebDriverException:
        return False


def _password_field(driver: webdriver.Chrome):
    def pick(elements):
        visible = [item for item in elements if _shown(item) and item.size.get("width", 0) > 2]
        return visible[0] if visible else None

    driver.switch_to.default_content()
    found = pick(driver.find_elements(By.CSS_SELECTOR, "input[type='password']"))
    if found is not None:
        return found
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        driver.switch_to.default_content()
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found = pick(driver.find_elements(By.CSS_SELECTOR, "input[type='password']"))
        if found is not None:
            return found
    driver.switch_to.default_content()
    return None


def _first_text_input(driver: webdriver.Chrome):
    script = """
    for (const el of document.querySelectorAll("input")) {
      const type = (el.getAttribute("type") || "text").toLowerCase();
      if (type !== "text" && type !== "email") continue;
      if (!el.getClientRects().length) continue;
      return el;
    }
    return null;
    """
    driver.switch_to.default_content()
    found = driver.execute_script(script)
    if found is not None:
        return found
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        driver.switch_to.default_content()
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found = driver.execute_script(script)
        if found is not None:
            return found
    driver.switch_to.default_content()
    return None


def _page_has(driver: webdriver.Chrome, text: str) -> bool:
    return _norm(text) in _norm(_visible_text(driver))


def _row_visible(driver: webdriver.Chrome, filename: str) -> bool:
    text = _norm(_visible_text(driver))
    return _norm(filename) in text or _norm(Path(filename).stem) in text


def _visible_text(driver: webdriver.Chrome) -> str:
    driver.switch_to.default_content()
    parts: list[str] = []
    _collect_text(driver, parts, 0)
    driver.switch_to.default_content()
    return "\n".join(parts)


def _collect_text(driver: webdriver.Chrome, parts: list[str], depth: int) -> None:
    parts.append(_body_text(driver))
    if depth >= 3:
        return
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        _collect_text(driver, parts, depth + 1)
        try:
            driver.switch_to.parent_frame()
        except WebDriverException:
            driver.switch_to.default_content()
            return


def _body_text(driver: webdriver.Chrome) -> str:
    try:
        return driver.execute_script("return document.body ? document.body.innerText : ''") or ""
    except WebDriverException:
        return ""


def _error_text(driver: webdriver.Chrome) -> str:
    script = """
    const out = [];
    for (const node of document.querySelectorAll(".dijitDialog, [role='alert'], .dijitToaster")) {
      const style = getComputedStyle(node);
      if (style.display === "none" || style.visibility === "hidden" || !node.getClientRects().length) continue;
      const text = (node.innerText || "").replace(/\\s+/g, " ").trim();
      if (/erreur|obligatoire|invalide|required|echec|échec/i.test(text)) out.push(text.slice(0, 240));
    }
    return out;
    """
    found = []
    driver.switch_to.default_content()
    found.extend(driver.execute_script(script) or [])
    frames = driver.find_elements(By.CSS_SELECTOR, "iframe, frame")
    for frame in frames:
        driver.switch_to.default_content()
        try:
            driver.switch_to.frame(frame)
        except WebDriverException:
            continue
        found.extend(driver.execute_script(script) or [])
    driver.switch_to.default_content()
    return found[0] if found else ""


def _chrome(download_dir: Path | None = None) -> webdriver.Chrome:
    """Headless on the server: a disconnected remote desktop makes a visible window stall."""
    EPARAPHEUR_PROFILE.mkdir(parents=True, exist_ok=True)
    options = Options()
    options.page_load_strategy = "eager"
    chrome_bin = os.getenv("CHROME_BIN", "").strip()
    if chrome_bin:
        options.binary_location = chrome_bin
    options.add_argument(f"--user-data-dir={EPARAPHEUR_PROFILE}")
    options.add_argument("--window-size=1440,900")
    headless = os.getenv("SIGNIN_IN_BROWSER", "").strip().lower() in ("1", "true", "yes") or bool(os.getenv("IN_CONTAINER"))
    if headless:
        options.add_argument("--headless=new")
        options.add_argument("--disable-gpu")
        options.add_argument("--disable-dev-shm-usage")
    else:
        options.add_argument("--window-position=40,40")
    if os.getenv("IN_CONTAINER"):
        options.add_argument("--no-sandbox")
    # Ersal is on the internal network. Chrome keeps the Windows proxy settings, including
    # the bypass list. Forcing HTTP_PROXY would send this host through the GitHub proxy.
    options.accept_insecure_certs = True
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--disable-search-engine-choice-screen")
    prefs = {
        "credentials_enable_service": False,
        "profile.password_manager_enabled": False,
        "download.prompt_for_download": False,
        "plugins.always_open_pdf_externally": True,
    }
    if download_dir is not None:
        download_dir.mkdir(parents=True, exist_ok=True)
        prefs["download.default_directory"] = str(download_dir)
        prefs["download.directory_upgrade"] = True
    options.add_experimental_option("prefs", prefs)
    driver_path = os.getenv("CHROMEDRIVER", "").strip() or SeleniumManager().binary_paths(
        ["--browser", "chrome", "--skip-driver-in-path"]
    )["driver_path"]
    driver = webdriver.Chrome(service=Service(driver_path), options=options)
    driver.set_page_load_timeout(120)
    if headless:
        agent = driver.execute_script("return navigator.userAgent").replace("HeadlessChrome", "Chrome")
        driver.execute_cdp_cmd("Network.setUserAgentOverride", {"userAgent": agent})
    if download_dir is not None:
        payload = {"behavior": "allow", "downloadPath": str(download_dir), "eventsEnabled": True}
        try:
            driver.execute_cdp_cmd("Browser.setDownloadBehavior", payload)
        except WebDriverException:
            try:
                driver.execute_cdp_cmd("Page.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(download_dir)})
            except WebDriverException:
                pass
    return driver


def _page_clue(driver: webdriver.Chrome) -> str:
    """Where Chrome actually is, so a failed open says more than a blank error."""
    try:
        url = driver.current_url or ""
        title = driver.title or ""
    except WebDriverException:
        url, title = "", ""
    text = " ".join(_visible_text(driver).split())[:120]
    parts = [part for part in (url, title, text) if part and part != "about:blank"]
    return " · ".join(parts)[:220] or "a blank page"


def _snap(driver: webdriver.Chrome) -> None:
    try:
        SHOTS.mkdir(parents=True, exist_ok=True)
        driver.save_screenshot(str(SHOTS / "eparapheur.png"))
    except Exception:
        pass


def _readable(exc: Exception) -> str:
    if isinstance(exc, RuntimeError) and exc.args:
        return str(exc)[:300]
    text = ""
    if isinstance(exc, WebDriverException):
        text = ((exc.msg or str(exc)).splitlines() or [""])[0].removeprefix("Message:").strip()
    low = text.casefold()
    if any(part in low for part in ("session not created", "failed to start", "chrome not reachable", "cannot find chrome")):
        return "Chrome could not open on this computer. Keep the Windows session signed in, then try again."
    if isinstance(exc, TimeoutException) or "timed out" in low or "timeout" in low:
        return "Ersal took too long to open. Try again."
    if text:
        return text[:240]
    return "The send to Eparapheur stopped unexpectedly."


def _load() -> dict:
    empty = {"username": "", "password": "", "company": "", "provider": "", "approver": "", "sent": {}}
    try:
        data = json.loads(EPARAPHEUR.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(data, dict):
        return empty
    data.setdefault("sent", {})
    return data


def _save(data: dict) -> None:
    temporary = EPARAPHEUR.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(EPARAPHEUR)


def _norm(value: str) -> str:
    text = unicodedata.normalize("NFD", value or "")
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = re.sub(r"[^a-z0-9]+", " ", text.casefold())
    return " ".join(text.split())


def _has(text: str, word: str) -> bool:
    return f" {word} " in f" {text} "
