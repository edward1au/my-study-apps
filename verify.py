#!/usr/bin/env python3
"""
Lightweight local verification script for single-file PWAs.
Zero external dependencies — uses macOS Python 3, Apple JavaScriptCore (jsc),
and headless Google Chrome via Chrome DevTools Protocol (--remote-debugging-pipe).

Usage:
  python3 verify.py                 # Verify all discovered PWA HTML files
  python3 verify.py <file.html>...  # Verify specific HTML file(s)
  python3 verify.py --strict        # Treat warnings as failures (exit 1)
"""

import fcntl
import glob
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse

JSC_PATH = "/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc"
CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
]

VIEWPORTS = [
    ("iPhone-SE-375", 375, 667, True),
    ("iPhone-15-390", 390, 844, True),
    ("iPad-768", 768, 1024, True),
    ("Desktop-1280", 1280, 800, False),
]

# Known core button selectors per app (auto-matched by filename/folder; falls back to generic check)
CORE_BUTTON_EXPECTATIONS = {
    "nihongo": [
        "#btn-stage",
        "#btn-speed",
        "#btn-cloud",
        "#btn-backup",
        "#btn-theme",
        ".dnav-btn[data-tab='dashboard']",
        ".mnav-btn[data-tab='dashboard']",
    ],
    "cap": [
        "#desktop-nav button",
        "#mobile-nav button",
        "header button",
    ],
    "yutabi": [
        "#btn-stage",
        "#btn-speed",
        "#btn-ps-open",
        "#btn-backup-open",
        "#btn-theme",
        ".dnav-btn[data-tab='plan']",
        ".mnav-btn[data-tab='plan']",
    ],
}


def find_chrome():
    for path in CHROME_CANDIDATES:
        if path and os.path.isfile(path):
            return path
    return None


def discover_html_files(root_dir):
    found = set()
    # Flat *.html in root
    for p in glob.glob(os.path.join(root_dir, "*.html")):
        found.add(os.path.abspath(p))
    # Subdirectory <app>/index.html
    for p in glob.glob(os.path.join(root_dir, "*", "index.html")):
        found.add(os.path.abspath(p))
    return sorted(found)


def check_js_syntax_and_duplicates(filepath, text):
    errors = []
    warnings = []
    script_re = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.S | re.I)
    combined_classic = []

    has_jsc = os.path.isfile(JSC_PATH)
    if not has_jsc:
        warnings.append("JavaScriptCore (jsc) not found; skipping standalone JSC syntax pre-check.")

    for idx, m in enumerate(script_re.finditer(text), 1):
        attrs = m.group(1).strip()
        code = m.group(2)
        start_line = text[: m.start()].count("\n") + 1
        is_src = "src=" in attrs.lower()
        is_module = bool(re.search(r"""type\s*=\s*["']module["']""", attrs, re.I))

        if is_src or not code.strip():
            continue

        # 1. JSC syntax check (exact Safari JS parser)
        if has_jsc:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
                tf.write(code)
                tpath = tf.name
            try:
                if is_module:
                    expr = (
                        f"try {{ checkModuleSyntax(read({tpath!r})); print('OK'); }} "
                        f"catch(e) {{ print('ERR:' + e + ' (line ' + ({start_line - 1} + (e.line||0)) + ')'); }}"
                    )
                else:
                    expr = (
                        f"try {{ checkSyntax({tpath!r}); print('OK'); }} "
                        f"catch(e) {{ print('ERR:' + e + ' (line ' + ({start_line - 1} + (e.line||0)) + ')'); }}"
                    )
                res = subprocess.run([JSC_PATH, "-e", expr], capture_output=True, text=True, timeout=10)
                out = (res.stdout + res.stderr).strip()
                if not out.startswith("OK"):
                    errors.append(f"<script #{idx}> (L{start_line}) JS syntax error: {out}")
            finally:
                os.unlink(tpath)

        if not is_module:
            combined_classic.append((start_line, code))

        # 2. Top-level duplicate declaration check (brace-depth aware)
        depth = 0
        line_start_depth = [0]
        i, n = 0, len(code)
        while i < n:
            ch = code[i]
            if ch == "\n":
                line_start_depth.append(depth)
                i += 1
            elif ch == "/" and i + 1 < n and code[i + 1] == "/":
                while i < n and code[i] != "\n":
                    i += 1
            elif ch == "/" and i + 1 < n and code[i + 1] == "*":
                i += 2
                while i + 1 < n and not (code[i] == "*" and code[i + 1] == "/"):
                    if code[i] == "\n":
                        line_start_depth.append(depth)
                    i += 1
                i += 2
            elif ch in ('"', "'", "`"):
                q = ch
                i += 1
                while i < n and code[i] != q:
                    if code[i] == "\\":
                        i += 2
                        continue
                    if code[i] == "\n":
                        line_start_depth.append(depth)
                    i += 1
                i += 1
            elif ch == "{":
                depth += 1
                i += 1
            elif ch == "}":
                depth -= 1
                i += 1
            else:
                i += 1

        decls = {}
        for off, ln in enumerate(code.splitlines()):
            if off < len(line_start_depth) and line_start_depth[off] == 0:
                dm = re.match(
                    r"^\s*(?:export\s+)?(async\s+function|function|let|const|var|class)\s+([A-Za-z_$][\w$]*)",
                    ln,
                )
                if dm:
                    decls.setdefault(dm.group(2), []).append((start_line + off, dm.group(1)))

        for name, locs in decls.items():
            if len(locs) > 1:
                loc_str = ", ".join(f"L{l} ({k})" for l, k in locs)
                errors.append(f"<script #{idx}> duplicate top-level declaration `{name}` at {loc_str}")

    # 3. Cross-script duplicate lexical bindings (classic scripts share global scope)
    if has_jsc and len(combined_classic) > 1:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
            tf.write("\n;\n".join(c for _, c in combined_classic))
            tpath = tf.name
        try:
            expr = f"try {{ checkSyntax({tpath!r}); print('OK'); }} catch(e) {{ print('ERR:' + e); }}"
            res = subprocess.run([JSC_PATH, "-e", expr], capture_output=True, text=True, timeout=10)
            out = (res.stdout + res.stderr).strip()
            if not out.startswith("OK"):
                errors.append(f"Combined classic <script> conflict: {out}")
        finally:
            os.unlink(tpath)

    return errors, warnings


def check_mobile_safari_static(text):
    errors = []
    warnings = []
    styles = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", text, re.S | re.I))
    markup_and_js = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.S | re.I)

    has_translucent = bool(
        re.search(r"""apple-mobile-web-app-status-bar-style["'][^>]*black-translucent""", text, re.I)
    )
    has_viewport_cover = "viewport-fit=cover" in text
    has_top_safe_area = "safe-area-inset-top" in styles or "safe-area-inset-top" in markup_and_js
    has_bottom_safe_area = "safe-area-inset-bottom" in styles or "safe-area-inset-bottom" in markup_and_js
    has_fixed_bottom_nav = bool(re.search(r"""id=["']mobile-nav["']|class=["'][^"']*mobile-nav""", markup_and_js))

    if has_translucent and not has_viewport_cover:
        errors.append(
            "Mobile Safari PWA: `black-translucent` status bar is set without `viewport-fit=cover` in <meta name='viewport'>."
        )
    if (has_translucent or has_viewport_cover) and not has_top_safe_area:
        errors.append(
            "Mobile Safari header overlap risk: no `env(safe-area-inset-top)` padding found for top header/overlays."
        )
    if has_fixed_bottom_nav and not has_bottom_safe_area:
        warnings.append(
            "Mobile Safari bottom bar: fixed mobile nav lacks `env(safe-area-inset-bottom)` padding for Home Indicator."
        )

    # Check if toast has fixed top without safe-area-inset-top
    toast_m = re.search(r"\.toast\s*\{([^}]+)\}", styles, re.S)
    if toast_m and "top:" in toast_m.group(1) and "safe-area-inset-top" not in toast_m.group(1):
        warnings.append("Mobile Safari toast overlap: `.toast` uses fixed `top:` without `env(safe-area-inset-top)`.")

    # Check for dead CSS from mobile header fixes
    for cls in ("brand", "brand-title", "header-inner", "controls"):
        if re.search(rf"\.{cls}\b", styles) and not re.search(rf"""class=["'][^"']*\b{cls}\b""", markup_and_js):
            warnings.append(f"Dead mobile CSS: `.{cls}` is styled in <style> but never used in HTML/JS.")

    # Check color-mix() without solid fallback
    style_lines = styles.splitlines()
    for idx, ln in enumerate(style_lines):
        if "color-mix(" in ln:
            prev = style_lines[idx - 1].strip() if idx > 0 else ""
            if "background" not in prev:
                warnings.append(
                    f"Safari < 16.2 compatibility: `color-mix()` used without a solid `background:` fallback before it."
                )

    return errors, warnings


class CDPClient:
    def __init__(self, chrome_path):
        self.tmpdir = tempfile.mkdtemp(prefix="pwa-verify-chrome-")
        self.p2c_r, self.p2c_w = os.pipe()
        self.c2p_r, self.c2p_w = os.pipe()

        def setup_fds():
            r_hi = fcntl.fcntl(self.p2c_r, fcntl.F_DUPFD, 10)
            w_hi = fcntl.fcntl(self.c2p_w, fcntl.F_DUPFD, 10)
            os.dup2(r_hi, 3)
            os.dup2(w_hi, 4)
            os.set_inheritable(3, True)
            os.set_inheritable(4, True)
            for fd in (self.p2c_r, self.p2c_w, self.c2p_r, self.c2p_w, r_hi, w_hi):
                if fd not in (3, 4):
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        self.proc = subprocess.Popen(
            [
                chrome_path,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--allow-file-access-from-files",
                f"--user-data-dir={self.tmpdir}",
                "--remote-debugging-pipe",
                "--disable-extensions",
                "--no-first-run",
                "--mute-audio",
            ],
            close_fds=False,
            preexec_fn=setup_fds,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.close(self.p2c_r)
        os.close(self.c2p_w)
        self.buf = b""
        self.msg_id = 0
        self.events = []

    def send(self, method, params=None, sid=None):
        self.msg_id += 1
        mid = self.msg_id
        payload = {"id": mid, "method": method}
        if params is not None:
            payload["params"] = params
        if sid is not None:
            payload["sessionId"] = sid
        os.write(self.p2c_w, (json.dumps(payload) + "\0").encode())
        while True:
            msg = self._read_msg()
            if msg.get("id") == mid:
                return msg
            self.events.append(msg)

    def wait_for_event(self, method_name, sid=None, timeout=5.0):
        end = time.time() + timeout
        for ev in self.events:
            if ev.get("method") == method_name and (sid is None or ev.get("sessionId") == sid):
                return True
        while time.time() < end:
            r, _, _ = select.select([self.c2p_r], [], [], max(0.01, end - time.time()))
            if not r:
                break
            chunk = os.read(self.c2p_r, 65536)
            if not chunk:
                break
            self.buf += chunk
            while b"\0" in self.buf:
                raw, self.buf = self.buf.split(b"\0", 1)
                if raw:
                    ev = json.loads(raw.decode())
                    self.events.append(ev)
                    if ev.get("method") == method_name and (sid is None or ev.get("sessionId") == sid):
                        return True
        return False

    def drain_events(self, wait=0.2):
        end = time.time() + wait
        while time.time() < end:
            r, _, _ = select.select([self.c2p_r], [], [], max(0.01, end - time.time()))
            if not r:
                break
            chunk = os.read(self.c2p_r, 65536)
            if not chunk:
                break
            self.buf += chunk
            while b"\0" in self.buf:
                raw, self.buf = self.buf.split(b"\0", 1)
                if raw:
                    self.events.append(json.loads(raw.decode()))

    def _read_msg(self):
        while b"\0" not in self.buf:
            chunk = os.read(self.c2p_r, 65536)
            if not chunk:
                raise RuntimeError("Headless Chrome CDP pipe closed unexpectedly")
            self.buf += chunk
        raw, self.buf = self.buf.split(b"\0", 1)
        return json.loads(raw.decode())

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
        os.close(self.p2c_w)
        os.close(self.c2p_r)
        shutil.rmtree(self.tmpdir, ignore_errors=True)


INSPECT_DOM_JS = r"""((expectedSelectors) => {
  const vw = window.innerWidth;
  const docOverflow = document.documentElement.scrollWidth > vw + 1;

  // Count visible buttons
  const allButtons = Array.from(document.querySelectorAll('button'));
  const visibleButtons = allButtons.filter(b => {
    const s = getComputedStyle(b);
    const r = b.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0;
  });

  // Check expected core selectors (must exist in DOM; at least one matching element present)
  const missingSelectors = [];
  for (const sel of expectedSelectors) {
    if (!document.querySelector(sel)) missingSelectors.push(sel);
  }

  // Header geometry & overlap audit
  const header = document.querySelector('header');
  let headerIssues = [];
  let headerWrapWarnings = [];
  if (header) {
    const hs = getComputedStyle(header);
    const hr = header.getBoundingClientRect();
    if (hs.display !== 'none' && hr.height > 0) {
      const inner = header.querySelector('.header-inner') || header;
      if (header.scrollWidth > vw + 1 || inner.scrollWidth > inner.clientWidth + 1) {
        headerIssues.push(`Header horizontal overflow (${inner.scrollWidth}px > ${inner.clientWidth}px)`);
      }
      const brand = header.querySelector('.brand') || header.firstElementChild;
      const nav = header.querySelector('.desktop-nav');
      const ctrl = header.querySelector('.controls') || header.lastElementChild;
      const boxes = [];
      if (brand && getComputedStyle(brand).display !== 'none') {
        const br = brand.getBoundingClientRect();
        if (br.width > 0) boxes.push(['brand', br]);
      }
      if (nav && getComputedStyle(nav).display !== 'none') {
        const nr = nav.getBoundingClientRect();
        if (nr.width > 0) boxes.push(['desktop-nav', nr]);
      }
      if (ctrl && ctrl !== brand && getComputedStyle(ctrl).display !== 'none') {
        const cr = ctrl.getBoundingClientRect();
        if (cr.width > 0) boxes.push(['controls', cr]);
      }
      for (let i = 0; i < boxes.length; i++) {
        for (let j = i + 1; j < boxes.length; j++) {
          const [n1, a] = boxes[i], [n2, b] = boxes[j];
          const ox = Math.min(a.right, b.right) - Math.max(a.left, b.left);
          const oy = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
          if (ox > 1 && oy > 1) {
            headerIssues.push(`${n1} overlaps ${n2} by ${Math.round(ox)}x${Math.round(oy)}px`);
          }
        }
      }
      const headerBtns = Array.from(header.querySelectorAll('button')).filter(b => {
        const s = getComputedStyle(b);
        const r = b.getBoundingClientRect();
        return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0;
      });
      for (const b of headerBtns) {
        const r = b.getBoundingClientRect();
        const label = b.id || b.textContent.trim().slice(0, 14);
        if (r.right > vw + 1 || r.left < -1) {
          headerIssues.push(`Header button '${label}' clipped outside viewport (right=${Math.round(r.right)}, vw=${vw})`);
        }
        if (r.height > 42) {
          headerWrapWarnings.push(`Header button '${label}' wrapped vertically (h=${Math.round(r.height)}px)`);
        }
      }
    }
  }

  return {
    vw,
    docScrollW: document.documentElement.scrollWidth,
    docOverflow,
    totalButtons: allButtons.length,
    visibleButtons: visibleButtons.length,
    missingSelectors,
    headerIssues,
    headerWrapWarnings,
  };
})"""


def get_expected_selectors(filepath):
    low = filepath.lower()
    for key, sels in CORE_BUTTON_EXPECTATIONS.items():
        if key in low:
            return sels
    return ["button"]


def run_browser_checks(cdp, filepath):
    errors = []
    warnings = []
    file_url = "file://" + urllib.parse.quote(filepath)
    expected = get_expected_selectors(filepath)
    seen_errors = set()
    seen_warnings = set()

    for vp_name, w, h, mobile in VIEWPORTS:
        cdp.events.clear()
        tid = cdp.send("Target.createTarget", {"url": "about:blank"})["result"]["targetId"]
        sid = cdp.send("Target.attachToTarget", {"targetId": tid, "flatten": True})["result"]["sessionId"]
        try:
            cdp.send("Page.enable", sid=sid)
            cdp.send("Runtime.enable", sid=sid)
            cdp.send("Log.enable", sid=sid)
            cdp.send(
                "Emulation.setDeviceMetricsOverride",
                {"width": w, "height": h, "deviceScaleFactor": 2 if mobile else 1, "mobile": mobile},
                sid=sid,
            )
            cdp.send("Page.navigate", {"url": file_url}, sid=sid)
            cdp.wait_for_event("Page.loadEventFired", sid=sid, timeout=5.0)
            cdp.drain_events(0.25)

            expr = f"({INSPECT_DOM_JS})({json.dumps(expected)})"
            eval_res = cdp.send("Runtime.evaluate", {"expression": expr, "returnByValue": True}, sid=sid)
            cdp.drain_events(0.1)

            # Collect runtime/console/network errors
            for ev in cdp.events:
                m = ev.get("method")
                p = ev.get("params", {})
                if m == "Runtime.exceptionThrown":
                    ex = p.get("exceptionDetails", {})
                    desc = ex.get("exception", {}).get("description", ex.get("text", "Unknown exception"))
                    line = ex.get("lineNumber")
                    msg = f"Uncaught JS exception (L{line + 1 if isinstance(line, int) else '?'}): {desc.splitlines()[0]}"
                    if msg not in seen_errors:
                        seen_errors.add(msg)
                        errors.append(msg)
                elif m == "Runtime.consoleAPICalled" and p.get("type") == "error":
                    args = " ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args", []))
                    msg = f"console.error: {args}"
                    if msg not in seen_errors:
                        seen_errors.add(msg)
                        errors.append(msg)
                elif m == "Log.entryAdded" and p.get("entry", {}).get("level") == "error":
                    entry = p["entry"]
                    url = entry.get("url", "")
                    text = entry.get("text", "")
                    if url.startswith("http://") or url.startswith("https://"):
                        msg = f"External CDN failed offline: {url} ({text})"
                        if msg not in seen_warnings:
                            seen_warnings.add(msg)
                            warnings.append(msg)
                    else:
                        msg = f"Browser log error ({entry.get('source')}): {text} {url}".strip()
                        if msg not in seen_errors:
                            seen_errors.add(msg)
                            errors.append(msg)

            val = eval_res.get("result", {}).get("result", {}).get("value") or {}
            if val.get("visibleButtons", 0) == 0:
                errors.append(f"[{vp_name}] Zero visible buttons rendered (total DOM buttons: {val.get('totalButtons', 0)})")
            if val.get("missingSelectors"):
                errors.append(f"[{vp_name}] Missing core button selectors: {val['missingSelectors']}")
            if val.get("docOverflow"):
                errors.append(f"[{vp_name}] Horizontal page overflow ({val.get('docScrollW')}px > {val.get('vw')}px)")
            for issue in val.get("headerIssues", []):
                errors.append(f"[{vp_name}] {issue}")
            for w_msg in val.get("headerWrapWarnings", []):
                tagged = f"[{vp_name}] {w_msg}"
                if tagged not in seen_warnings:
                    seen_warnings.add(tagged)
                    warnings.append(tagged)

            # Click primary navigation tabs on desktop viewport to verify zero runtime exceptions
            if vp_name == "Desktop-1280":
                cdp.events.clear()
                cdp.send(
                    "Runtime.evaluate",
                    {
                        "expression": """(() => {
                          const tabs = document.querySelectorAll('.dnav-btn, #desktop-nav button');
                          tabs.forEach(b => b.click());
                          return tabs.length;
                        })()""",
                        "returnByValue": True,
                    },
                    sid=sid,
                )
                cdp.drain_events(0.15)
                for ev in cdp.events:
                    if ev.get("method") == "Runtime.exceptionThrown":
                        ex = ev["params"].get("exceptionDetails", {})
                        desc = ex.get("exception", {}).get("description", ex.get("text", ""))
                        errors.append(f"[Tab click] Uncaught JS exception: {desc.splitlines()[0]}")
        finally:
            cdp.send("Target.closeTarget", {"targetId": tid})

    return errors, warnings


def main():
    args = sys.argv[1:]
    strict = "--strict" in args
    file_args = [a for a in args if not a.startswith("-")]

    root_dir = os.path.dirname(os.path.abspath(__file__))
    if file_args:
        html_files = [os.path.abspath(f) for f in file_args]
    else:
        html_files = discover_html_files(root_dir)

    if not html_files:
        print("No HTML files found to verify.")
        return 1

    chrome_path = find_chrome()
    cdp = CDPClient(chrome_path) if chrome_path else None
    if not cdp:
        print("WARNING: Google Chrome / Chromium not found — running static checks only.\n")

    total_errors = 0
    total_warnings = 0

    try:
        for filepath in html_files:
            rel = os.path.relpath(filepath, root_dir)
            print("=" * 72)
            print(f"VERIFYING: {rel}")
            if not os.path.isfile(filepath):
                print(f"  [ERROR] File not found: {filepath}")
                total_errors += 1
                continue

            text = open(filepath, encoding="utf-8").read()
            js_errs, js_warns = check_js_syntax_and_duplicates(filepath, text)
            css_errs, css_warns = check_mobile_safari_static(text)
            rt_errs, rt_warns = run_browser_checks(cdp, filepath) if cdp else ([], [])

            errs = js_errs + css_errs + rt_errs
            warns = js_warns + css_warns + rt_warns
            total_errors += len(errs)
            total_warnings += len(warns)

            if not errs and not warns:
                print("  PASS — 0 errors, 0 warnings")
            else:
                for e in errs:
                    print(f"  [FAIL] {e}")
                for w in warns:
                    print(f"  [WARN] {w}")
                status = "FAIL" if errs or (strict and warns) else "PASS (with warnings)"
                print(f"  => {status}: {len(errs)} error(s), {len(warns)} warning(s)")
    finally:
        if cdp:
            cdp.close()

    print("=" * 72)
    print(f"SUMMARY: {len(html_files)} file(s) checked | {total_errors} error(s) | {total_warnings} warning(s)")
    if total_errors > 0 or (strict and total_warnings > 0):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
