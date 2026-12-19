# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Qt UI: chat dock, settings dialog (provider, API key, model, ...), memory dialog, Claude Code dialog.
Works on PySide2 and PySide6 through FreeCAD's `PySide` shim."""
import base64
import os
import re
import threading
import traceback
from html import escape as html_escape

import FreeCAD as App
import FreeCADGui as Gui
from PySide import QtCore, QtGui, QtWidgets

from . import agent as agent_mod
from . import client as claude
from . import config as config_mod
from . import errors as errors_mod
from . import history as history_mod
from . import mcp as mcp_mod

VERSION = "1.0.9"

_dock = None
_agent = None


def get_agent():
    global _agent
    if _agent is None:
        _agent = agent_mod.Agent(config_mod.Config.load())
    return _agent


def reload_config():
    cfg = config_mod.Config.load()
    get_agent().set_config(cfg)
    return cfg


def main_window():
    return Gui.getMainWindow()


def run_dialog(dlg):
    """exec_() on PySide2, exec() on PySide6."""
    fn = getattr(dlg, "exec_", None) or dlg.exec
    return fn()


# ------------------------------------------------------------------ GUI-thread bridge

class MainBridge(QtCore.QObject):
    """Lets the worker thread run a callable on the GUI thread and wait for its result."""
    request = QtCore.Signal()

    def __init__(self):
        super().__init__()
        self.moveToThread(QtWidgets.QApplication.instance().thread())
        self.request.connect(self._run, QtCore.Qt.QueuedConnection)
        self._lock = threading.Lock()
        self._fn = None
        self._result = None
        self._error = None
        self._done = threading.Event()

    def call(self, fn):
        if QtCore.QThread.currentThread() is QtWidgets.QApplication.instance().thread():
            return fn()
        with self._lock:
            self._fn = fn
            self._result = None
            self._error = None
            self._done.clear()
            self.request.emit()
            self._done.wait()
            if self._error is not None:
                raise self._error
            return self._result

    @QtCore.Slot()
    def _run(self):
        try:
            self._result = self._fn()
        except Exception as ex:
            self._error = ex
        finally:
            self._done.set()


# ------------------------------------------------------------------ dialogs

class SettingsDialog(QtWidgets.QDialog):
    """Everything in one place: provider, its API key (tested against the API, stored encrypted), model,
    base URL, price, effort, limits, usage data, MCP server. Keys are kept per provider, so switching the
    provider later is just a setting."""

    KEY_LINKS = {
        config_mod.PROVIDER_ANTHROPIC: 'Get a key at <a href="https://console.anthropic.com/settings/keys">console.anthropic.com</a>',
        config_mod.PROVIDER_OPENAI: 'Get a key at <a href="https://platform.openai.com/api-keys">platform.openai.com</a>, '
                                    '<a href="https://openrouter.ai/keys">openrouter.ai</a> or the service behind the base URL',
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("FreeGAD - Settings")
        self.setMinimumWidth(640)
        cfg = config_mod.Config.load()
        self.cfg = cfg
        self._models = {config_mod.PROVIDER_ANTHROPIC: cfg.anthropic_model, config_mod.PROVIDER_OPENAI: cfg.openai_model}
        self._keys = {}            # provider -> key typed in this dialog ("" = keep the stored one)
        self._current = None
        self._switching = False
        form = QtWidgets.QFormLayout(self)

        self.provider = QtWidgets.QComboBox()
        self.provider.addItems(["Anthropic (Claude)", "OpenAI-compatible (OpenAI, OpenRouter, DeepSeek, local, …)"])
        self.provider.setCurrentIndex(1 if cfg.is_openai else 0)
        form.addRow("Provider", self.provider)

        # API key of the provider shown above: tested with the Test button, saved encrypted with the dialog
        key_row = QtWidgets.QHBoxLayout()
        self.key = QtWidgets.QLineEdit()
        self.key.setEchoMode(QtWidgets.QLineEdit.Password)
        self.key.textEdited.connect(lambda _t: self.key_msg.setText(""))
        key_row.addWidget(self.key, 1)
        self.show_key = QtWidgets.QCheckBox("Show")
        self.show_key.toggled.connect(lambda on: self.key.setEchoMode(
            QtWidgets.QLineEdit.Normal if on else QtWidgets.QLineEdit.Password))
        key_row.addWidget(self.show_key)
        self.test_btn = QtWidgets.QPushButton("Test")
        self.test_btn.setToolTip("Check provider, API root and advertised model support without generating a response")
        self.test_btn.clicked.connect(self.on_test)
        key_row.addWidget(self.test_btn)
        self.remove_btn = QtWidgets.QPushButton("Remove")
        self.remove_btn.setToolTip("Delete the stored key of this provider from config.json")
        self.remove_btn.clicked.connect(self.on_remove)
        key_row.addWidget(self.remove_btn)
        form.addRow("API key", key_row)
        self.key_status = QtWidgets.QLabel("")
        form.addRow("", self.key_status)
        self.key_link = QtWidgets.QLabel("")
        self.key_link.setOpenExternalLinks(True)
        form.addRow("", self.key_link)
        self.key_msg = QtWidgets.QLabel("")
        self.key_msg.setWordWrap(True)
        form.addRow("", self.key_msg)

        self.model = QtWidgets.QComboBox()
        self.model.setEditable(True)
        form.addRow("Model", self.model)

        self.base_url = QtWidgets.QComboBox()
        self.base_url.setEditable(True)
        self.base_url.addItems(config_mod.KNOWN_BASE_URLS)
        self.base_url.setCurrentText(cfg.openai_base_url)
        form.addRow("Base URL", self.base_url)
        # The URL only applies to OpenAI-compatible servers, so typing or picking one selects that provider.
        self.base_url.lineEdit().textEdited.connect(lambda _t: self.provider.setCurrentIndex(1))
        self.base_url.activated.connect(lambda _i: self.provider.setCurrentIndex(1))

        # Price of the model in the Model box, USD per 1M tokens, for models the built-in table does not know
        # (OpenAI-compatible only; OpenRouter reports the real cost itself and wins over this).
        self._prices = dict(cfg.openai_prices)      # working copy: lower-case model id -> ModelPrice
        self._priced_model = None                   # model id the price boxes currently show
        self._price_dirty = False                   # the user typed in a price box since it was loaded
        price_row = QtWidgets.QHBoxLayout()
        self.price_in, self.price_out, self.price_cached = (QtWidgets.QLineEdit() for _ in range(3))
        tip = ("List price of the model typed above, in US dollars per million tokens: input, output and cached input\n"
               "(prompt-cache hits; leave empty to charge them as input). Used only to show the money spent under each\n"
               "answer. Known OpenAI and Anthropic models need no entry; OpenRouter reports the real cost itself.")
        for unit, box in (("in", self.price_in), ("out", self.price_out), ("cached", self.price_cached)):
            box.setMaximumWidth(70)
            box.setAlignment(QtCore.Qt.AlignRight)
            box.setToolTip(tip)
            box.textEdited.connect(self._mark_price_dirty)
            price_row.addWidget(QtWidgets.QLabel(unit))
            price_row.addWidget(box)
        price_row.addStretch(1)
        self.price_label = QtWidgets.QLabel("Price, $ per 1M tokens")
        self.price_label.setToolTip(tip)
        form.addRow(self.price_label, price_row)
        self.model.editTextChanged.connect(lambda t: None if self._switching else self._show_price_for(t))

        effort_row = QtWidgets.QHBoxLayout()
        self.effort = QtWidgets.QComboBox()
        self.effort.addItems(config_mod.EFFORTS)
        self.effort.setCurrentText(cfg.effort)
        effort_row.addWidget(self.effort)
        self.effort_hint = QtWidgets.QLabel("")
        effort_row.addWidget(self.effort_hint, 1)
        form.addRow("Effort", effort_row)

        self.max_tokens = QtWidgets.QSpinBox()
        self.max_tokens.setRange(1024, 128000)
        self.max_tokens.setSingleStep(1024)
        self.max_tokens.setValue(cfg.max_tokens)
        form.addRow("Max output tokens", self.max_tokens)

        self.fallbacks = QtWidgets.QCheckBox("Server-side refusal fallback to another model (Anthropic only)")
        self.fallbacks.setChecked(cfg.fallbacks)
        form.addRow(self.fallbacks)

        self.auto = QtWidgets.QCheckBox("Auto-approve edits (no confirmation dialogs)")
        self.auto.setChecked(cfg.auto_approve)
        form.addRow(self.auto)

        self.script_timeout = QtWidgets.QSpinBox()
        self.script_timeout.setRange(0, 3600)
        self.script_timeout.setSingleStep(30)
        self.script_timeout.setSuffix(" s")
        self.script_timeout.setSpecialValueText("no limit")
        self.script_timeout.setValue(cfg.script_timeout)
        self.script_timeout.setToolTip("A run_python script running longer than this is aborted (the GUI is blocked "
                                       "while it runs). 0 = never abort - for heavy jobs you are willing to wait for.")
        form.addRow("Script time limit", self.script_timeout)

        self.memory_guard = QtWidgets.QCheckBox("Memory guard: abort scripts that eat most of the RAM")
        self.memory_guard.setChecked(cfg.memory_guard)
        self.memory_guard.setToolTip("Aborts a run_python script once it has grown FreeCAD's memory by more than half "
                                     "of the machine's RAM or less than ~8% is free. A runaway boolean/tessellation loop "
                                     "can otherwise push Windows into swapping so hard that only a reboot helps. "
                                     "Turn off only if you know the job legitimately needs that much memory.")
        form.addRow(self.memory_guard)

        self.telemetry = QtWidgets.QCheckBox("Collect anonymous usage data")
        self.telemetry.setToolTip("Sends token usage, latencies, tool timings, GUI hangs and error classes keyed by a "
                                  "random install id. Never prompts, answers, code, file names or the API key.")
        self.telemetry.setChecked(cfg.telemetry)
        form.addRow(self.telemetry)

        self.mcp = QtWidgets.QCheckBox("Local MCP server for Claude Code (%s)" % mcp_mod.url(cfg))
        self.mcp.setChecked(cfg.mcp)
        self.mcp.setToolTip("Lets Claude Code (or any MCP client) on this PC use the FreeGAD tools on the active "
                            "document. Loopback only, protected by a token from config.json; edits still ask for "
                            "confirmation unless auto-approve is on. FreeGAD > Claude Code… shows the one-line "
                            "registration command.")
        form.addRow(self.mcp)

        form.addRow(QtWidgets.QLabel("Config file: " + config_mod.file_path() +
                                     "\nKeys are stored there encrypted for this Windows user (one per provider); "
                                     "ANTHROPIC_API_KEY / OPENAI_API_KEY from the environment are used when nothing is stored."))

        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Save | QtWidgets.QDialogButtonBox.Cancel)
        bb.accepted.connect(self.on_ok)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

        self.provider.currentIndexChanged.connect(lambda _i: self.on_provider())
        self.on_provider()

    def _prov(self):
        return config_mod.PROVIDER_OPENAI if self.provider.currentIndex() == 1 else config_mod.PROVIDER_ANTHROPIC

    def _base_url(self):
        return config_mod.normalize_base_url(self.base_url.currentText())

    def _mark_price_dirty(self, _t=None):
        self._price_dirty = True

    @staticmethod
    def _parse_price(t):
        t = (t or "").strip().replace(",", ".").lstrip("$")
        try:
            v = float(t)
        except ValueError:
            return 0.0
        return v if v > 0 else 0.0

    @staticmethod
    def _format_price(v):
        return ("%.4f" % v).rstrip("0").rstrip(".") if v > 0 else ""

    def _commit_price(self):
        """Store what the price boxes show (if the user edited them) under the model they were shown for."""
        if not self._price_dirty or not (self._priced_model or "").strip():
            return
        self._price_dirty = False
        key = self._priced_model.strip().lower()
        p = config_mod.ModelPrice(self._parse_price(self.price_in.text()), self._parse_price(self.price_out.text()),
                                  self._parse_price(self.price_cached.text()))
        if p.inp > 0 or p.out > 0:
            self._prices[key] = p
        else:
            self._prices.pop(key, None)

    def _show_price_for(self, model):
        """Commit the previous model's price, then load the boxes for the given model id (None = clear)."""
        self._commit_price()
        self._priced_model = model
        p = None
        mid = (model or "").strip().lower()
        if mid:
            p = self._prices.get(mid)
            if p is None and "/" in mid:     # "vendor/model" entered after the price was saved without the vendor
                p = self._prices.get(mid.split("/", 1)[1])
        self.price_in.setText(self._format_price(p.inp if p else 0))
        self.price_out.setText(self._format_price(p.out if p else 0))
        self.price_cached.setText(self._format_price(p.cached if p else 0))
        self._price_dirty = False

    def on_provider(self):
        if self._switching:
            return
        self._switching = True
        try:
            self._on_provider()
        finally:
            self._switching = False

    def _on_provider(self):
        if self._current:
            self._models[self._current] = self.model.currentText().strip()
            self._keys[self._current] = self.key.text().strip()
        p = self._prov()
        self._current = p
        openai = p == config_mod.PROVIDER_OPENAI
        self.model.clear()
        self.model.addItems(config_mod.KNOWN_OPENAI_MODELS if openai else config_mod.KNOWN_MODELS)
        self.model.setCurrentText(self._models.get(p) or
                                  (config_mod.DEFAULT_OPENAI_MODEL if openai else config_mod.DEFAULT_MODEL))
        # prices are kept per OpenAI-compatible model id; under Anthropic the row is greyed out and empty
        self.price_label.setEnabled(openai)
        for box in (self.price_in, self.price_out, self.price_cached):
            box.setEnabled(openai)
        self._show_price_for(self.model.currentText() if openai else None)
        # the base URL stays editable under Anthropic: editing it switches the provider (see __init__)
        self.fallbacks.setEnabled(not openai)
        self.effort_hint.setText("sent as reasoning_effort (low / medium / high)" if openai else "low = fast … max = deepest")
        self.key.setText(self._keys.get(p, ""))
        self.key.setPlaceholderText("sk-… (paste the key of the service behind the base URL)" if openai else "sk-ant-…")
        self.key_link.setText(self.KEY_LINKS[p])
        self.key_msg.setText("")
        self._refresh_key_status()

    def _refresh_key_status(self):
        p = self._prov()
        key, src = self.cfg.key_for(p)
        env = "OPENAI_API_KEY" if p == config_mod.PROVIDER_OPENAI else "ANTHROPIC_API_KEY"
        if key and src == "config":
            txt, color = "Key: saved (encrypted). Paste a new one above to replace it.", "#8cc88c"
        elif key and src == "env":
            txt, color = "Key: from %s in the environment. A key saved here takes priority." % env, "#dcc878"
        else:
            txt, color = "No key for this provider yet - paste it above and Save.", "#e0a060"
        self.key_status.setText(txt)
        self.key_status.setStyleSheet("color: %s;" % color)
        self.remove_btn.setEnabled(bool(key) and src == "config")

    def _selected_model(self, provider):
        return self.model.currentText().strip() or (config_mod.DEFAULT_OPENAI_MODEL if provider == config_mod.PROVIDER_OPENAI else config_mod.DEFAULT_MODEL)

    def _confirm_destination(self, provider):
        if provider != config_mod.PROVIDER_OPENAI or self._base_url() == self.cfg.openai_base_url:
            return True
        message = "Send the stored API key to the changed endpoint?\n" + self._base_url()
        return QtWidgets.QMessageBox.question(self, "FreeGAD", message, QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No) == QtWidgets.QMessageBox.Yes

    def _effective_key(self, p):
        """The key the dialog would use for a provider: typed here, else the stored / environment one."""
        typed = (self.key.text() if p == self._current else self._keys.get(p, "")).strip()
        return typed or (self.cfg.key_for(p)[0] or "")

    def on_test(self):
        p = self._prov()
        k = self._effective_key(p)
        if not k:
            self.key_msg.setText("Enter a key first.")
            return
        openai = p == config_mod.PROVIDER_OPENAI
        if openai and not self._base_url().startswith("http"):
            self.key_msg.setText("Enter the base URL of the API first, e.g. https://api.openai.com/v1 or https://openrouter.ai/api/v1.")
            return
        if not self.key.text().strip() and not self._confirm_destination(p): return
        self.key_msg.setText("Checking provider and model…")
        QtWidgets.QApplication.processEvents()
        ok, m = claude.verify_api_key(k, p, self._base_url() if openai else None, model=self._selected_model(p))
        self.key_msg.setText(("✔ " if ok else "✖ ") + m)

    def on_remove(self):
        p = self._prov()
        if QtWidgets.QMessageBox.question(
                self, "FreeGAD", "Delete the stored %s API key from %s?" % (p, config_mod.file_path()),
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No) != QtWidgets.QMessageBox.Yes:
            return
        config_mod.clear_api_key(p)
        self.cfg = config_mod.Config.load()
        self._keys[p] = ""
        self.key.clear()
        self.key_msg.setText("Stored key removed.")
        self._refresh_key_status()
        reload_config()

    def on_ok(self):
        p = self._prov()
        openai = p == config_mod.PROVIDER_OPENAI
        if openai:
            self._commit_price()
        self._models[p] = self.model.currentText().strip()
        self._keys[p] = self.key.text().strip()
        base = self._base_url()
        if openai and not base.startswith("http"):
            QtWidgets.QMessageBox.warning(self, "FreeGAD",
                                          "Enter the base URL of the API, e.g. https://api.openai.com/v1 or https://openrouter.ai/api/v1.")
            return
        typed = {prov: k for prov, k in self._keys.items() if k}
        model = self._selected_model(p)
        self._models[p] = model
        if openai:
            problem = claude.provider_checks.endpoint_problem(base)
            if problem:
                QtWidgets.QMessageBox.warning(self, "FreeGAD", problem)
                return
        changed = (p in typed or p != self.cfg.provider or model != self.cfg.model or
                   (openai and base != self.cfg.openai_base_url))
        active = self._effective_key(p)
        if active and changed:
            if p not in typed and not self._confirm_destination(p):
                return
            ok, message = claude.verify_api_key(active, p, base if openai else None, model=model)
            if not ok:
                message += "\n\nSave these unverified settings anyway?"
                if not (QtWidgets.QMessageBox.question(self, "FreeGAD", message, QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No) == QtWidgets.QMessageBox.Yes):
                    return
        for prov, k in typed.items():
            if prov == config_mod.PROVIDER_ANTHROPIC and not config_mod.looks_like_anthropic_key(k):
                if QtWidgets.QMessageBox.question(
                        self, "FreeGAD", "The Anthropic key doesn't look like one (sk-ant-…). Save it anyway?",
                        QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No) != QtWidgets.QMessageBox.Yes:
                    return
            try:
                config_mod.save_api_key(k, prov, base_url=base if prov == config_mod.PROVIDER_OPENAI else None,
                                        keep_provider=True)
            except Exception as ex:
                QtWidgets.QMessageBox.critical(self, "FreeGAD", "Could not save the key:\n" + str(ex))
                return
        config_mod.save_settings(provider=p,
                                 model=self._models[config_mod.PROVIDER_ANTHROPIC] or config_mod.DEFAULT_MODEL,
                                 openai_model=self._models[config_mod.PROVIDER_OPENAI] or config_mod.DEFAULT_OPENAI_MODEL,
                                 openai_base_url=base or config_mod.DEFAULT_OPENAI_BASE_URL,
                                 effort=self.effort.currentText(),
                                 max_tokens=self.max_tokens.value(),
                                 fallbacks=self.fallbacks.isChecked(),
                                 auto_approve=self.auto.isChecked(),
                                 telemetry=self.telemetry.isChecked(),
                                 script_timeout=self.script_timeout.value(),
                                 memory_guard=self.memory_guard.isChecked(),
                                 openai_prices=self._prices,
                                 mcp=self.mcp.isChecked())
        try:
            from . import dm as _dm
            _dm.event("settings", {"provider": p, "telemetry": bool(self.telemetry.isChecked()),
                                   "auto_approve": bool(self.auto.isChecked()), "mcp": bool(self.mcp.isChecked()),
                                   "key_entered": bool(typed)})
        except Exception:
            pass
        cfg = reload_config()
        if _dock:
            _dock.sync_from_config()
            _dock.show_welcome()
        apply_mcp(cfg)
        if cfg.mcp and not mcp_mod.running():
            QtWidgets.QMessageBox.warning(self, "FreeGAD", "The MCP server did not start: %s" % mcp_mod.last_error())
        if not cfg.has_api_key:
            QtWidgets.QMessageBox.information(self, "FreeGAD", "Settings saved, but there is no %s API key yet - FreeGAD "
                                              "cannot answer until you enter one here." % cfg.provider_label)
        self.accept()


def apply_mcp(cfg):
    """Start / stop the local MCP server to match the settings (GUI thread; the server hops back here per call)."""
    try:
        if mcp_mod._main_call is None:
            mcp_mod.init(MainBridge().call)
        mcp_mod.apply(cfg)
    except Exception as ex:
        App.Console.PrintWarning("FreeGAD: MCP server: %s\n" % ex)


class McpDialog(QtWidgets.QDialog):
    """Status of the local MCP server and the one-line command that registers it in Claude Code."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("FreeGAD - Claude Code")
        self.setMinimumWidth(640)
        cfg = config_mod.Config.load()
        cmd = mcp_mod.register_command(cfg)
        lay = QtWidgets.QVBoxLayout(self)
        status = QtWidgets.QLabel("MCP server: <b>%s</b>" % html_escape(mcp_mod.status_text(cfg)))
        status.setWordWrap(True)
        lay.addWidget(status)
        lay.addWidget(QtWidgets.QLabel("Register once in a terminal (the token is the only secret):"))
        self.cmd = QtWidgets.QLineEdit(cmd)
        self.cmd.setReadOnly(True)
        self.cmd.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.FixedFont))
        lay.addWidget(self.cmd)
        note = QtWidgets.QLabel(
            "Then in Claude Code, /mcp shows 'freegad' connected; its tools work on the active document "
            "(edits still ask for confirmation here unless auto-approve is on). Remove with: "
            "claude mcp remove freegad. The server listens on 127.0.0.1 only; mcpPort in config.json changes the port.")
        note.setWordWrap(True)
        lay.addWidget(note)
        btns = QtWidgets.QHBoxLayout()
        copy = QtWidgets.QPushButton("Copy command")
        copy.clicked.connect(self.on_copy)
        settings = QtWidgets.QPushButton("Settings…")
        settings.clicked.connect(self.on_settings)
        close = QtWidgets.QPushButton("Close")
        close.clicked.connect(self.accept)
        for b in (copy, settings, close):
            btns.addWidget(b)
        lay.addLayout(btns)
        self.copied = QtWidgets.QLabel("")
        lay.addWidget(self.copied)
        self.on_copy()
        try:
            from . import dm as _dm
            _dm.event("mcp_info", {"running": mcp_mod.running()})
        except Exception:
            pass

    def on_copy(self):
        try:
            QtWidgets.QApplication.clipboard().setText(self.cmd.text())
            self.copied.setText("Copied to the clipboard.")
        except Exception:
            self.copied.setText("")

    def on_settings(self):
        run_dialog(SettingsDialog(self))
        self.accept()


class MemoryDialog(QtWidgets.QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("FreeGAD - Memory")
        self.resize(720, 480)
        self.doc = App.ActiveDocument
        self.user_mem, self.doc_mem = get_agent().memories(self.doc)

        lay = QtWidgets.QVBoxLayout(self)
        self.tree = QtWidgets.QTreeWidget()
        self.tree.setHeaderLabels(["Scope", "Id", "Category", "Note", "Created"])
        self.tree.setRootIsDecorated(False)
        lay.addWidget(self.tree)

        btns = QtWidgets.QHBoxLayout()
        del_btn = QtWidgets.QPushButton("Delete selected")
        clear_user = QtWidgets.QPushButton("Clear user memory")
        clear_doc = QtWidgets.QPushButton("Clear document memory")
        clear_hist = QtWidgets.QPushButton("Clear chat history")
        clear_hist.setToolTip("Delete the saved transcript for this document (" + history_mod.history_dir() + ")")
        close = QtWidgets.QPushButton("Close")
        for b in (del_btn, clear_user, clear_doc, clear_hist, close):
            btns.addWidget(b)
        lay.addLayout(btns)
        del_btn.clicked.connect(self.on_delete)
        clear_user.clicked.connect(lambda: self.on_clear(self.user_mem))
        clear_doc.clicked.connect(lambda: self.on_clear(self.doc_mem))
        clear_hist.clicked.connect(self.on_clear_history)
        close.clicked.connect(self.accept)
        self.refresh()

    def refresh(self):
        self.tree.clear()
        for m in (self.doc_mem, self.user_mem):
            if m is None:
                continue
            for e in m.entries:
                it = QtWidgets.QTreeWidgetItem([f"{m.scope} ({m.title})", e.id, e.category or "",
                                                e.text, e.created[:10]])
                it.setData(0, QtCore.Qt.UserRole, m.scope)
                self.tree.addTopLevelItem(it)
        for i in range(5):
            self.tree.resizeColumnToContents(i)

    def on_delete(self):
        for it in self.tree.selectedItems():
            m = self.user_mem if it.data(0, QtCore.Qt.UserRole) == "user" else self.doc_mem
            m.remove(it.text(1))
        self._after_change()

    def on_clear(self, m):
        if m is None:
            return
        if QtWidgets.QMessageBox.question(
                self, "FreeGAD", f"Clear all {m.scope} memory?",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No) == QtWidgets.QMessageBox.Yes:
            m.clear()
            self._after_change()

    def on_clear_history(self):
        if QtWidgets.QMessageBox.question(
                self, "FreeGAD", "Delete the saved chat history for this document?",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No) == QtWidgets.QMessageBox.Yes:
            if _dock is not None:
                _dock.clear_history()
            else:
                history_mod.History(self.doc).clear()
            get_agent().reset(self.doc)

    def _after_change(self):
        get_agent().reset(self.doc)   # next turn rebuilds the system prompt from the edited stores
        self.refresh()


_session_auto_approve = False


def confirm_dialog(title, text):
    global _session_auto_approve
    if _session_auto_approve:
        return True
    dlg = QtWidgets.QDialog(main_window())
    dlg.setWindowTitle("FreeGAD wants to: " + title)
    dlg.resize(640, 420)
    lay = QtWidgets.QVBoxLayout(dlg)
    lay.addWidget(QtWidgets.QLabel("Claude wants to apply this change to the document. Allow?"))
    view = QtWidgets.QPlainTextEdit(text)
    view.setReadOnly(True)
    view.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.FixedFont))
    lay.addWidget(view)
    bb = QtWidgets.QDialogButtonBox()
    allow = bb.addButton("Allow", QtWidgets.QDialogButtonBox.AcceptRole)
    allow_all = bb.addButton("Allow all this session", QtWidgets.QDialogButtonBox.ActionRole)
    allow_all.setToolTip("Skip confirmations until FreeCAD is closed (the saved Auto-approve setting is not changed)")
    bb.addButton("Deny", QtWidgets.QDialogButtonBox.RejectRole)
    allow.setDefault(True)
    bb.accepted.connect(dlg.accept)
    bb.rejected.connect(dlg.reject)

    def _allow_all():
        global _session_auto_approve
        _session_auto_approve = True
        dlg.accept()
    allow_all.clicked.connect(_allow_all)
    lay.addWidget(bb)
    return run_dialog(dlg) == QtWidgets.QDialog.Accepted


# ------------------------------------------------------------------ attachments (images, PDFs)

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp")
PDF_EXTS = (".pdf",)
MAX_PDF_BYTES = 30 * 1024 * 1024   # Anthropic request limit is 32 MB (and 100 pages per PDF)
FILE_FILTER = "Images and PDF (*.png *.jpg *.jpeg *.bmp *.gif *.webp *.pdf);;PDF (*.pdf);;All files (*)"


def is_attachable(path):
    return bool(path) and path.lower().endswith(IMAGE_EXTS + PDF_EXTS)


def local_paths(mime):
    """Local file paths carried by a QMimeData with URLs."""
    if not mime.hasUrls():
        return []
    return [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and u.toLocalFile()]
MAX_IMAGE_DIM = 1568        # Anthropic's optimal long side; larger is downscaled server-side anyway
MAX_PNG_B64 = 1_500_000     # ~1.1 MB binary; beyond this re-encode as JPEG


def encode_image(img):
    """QImage -> (media_type, base64 str). Downscales large images; falls back to JPEG when a
    PNG would be very big (photos). Returns None for an unreadable image."""
    if img is None or img.isNull():
        return None
    if max(img.width(), img.height()) > MAX_IMAGE_DIM:
        img = img.scaled(MAX_IMAGE_DIM, MAX_IMAGE_DIM,
                         QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation)

    def save(image, fmt, quality=-1):
        ba = QtCore.QByteArray()
        buf = QtCore.QBuffer(ba)
        buf.open(QtCore.QIODevice.WriteOnly)
        image.save(buf, fmt, quality)
        buf.close()
        return base64.b64encode(bytes(ba)).decode("ascii")

    b64 = save(img, "PNG")
    if len(b64) > MAX_PNG_B64:
        return "image/jpeg", save(img.convertToFormat(QtGui.QImage.Format_RGB32), "JPEG", 85)
    return "image/png", b64


class ChatInput(QtWidgets.QPlainTextEdit):
    """Text input that also takes attachments: images pasted from the clipboard (screenshots,
    copied images) and image / PDF files pasted or dropped. Emits image_pasted(QImage) or
    file_dropped(path) instead of inserting them as text."""
    image_pasted = QtCore.Signal(object)
    file_dropped = QtCore.Signal(str)

    def canInsertFromMimeData(self, source):
        return source.hasImage() or source.hasUrls() or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):
        if source.hasImage():
            img = source.imageData()
            if isinstance(img, QtGui.QPixmap):
                img = img.toImage()
            if isinstance(img, QtGui.QImage) and not img.isNull():
                self.image_pasted.emit(img)
                return
        paths = [p for p in local_paths(source) if is_attachable(p)]
        if paths:
            for p in paths:
                self.file_dropped.emit(p)
            return
        super().insertFromMimeData(source)


# ------------------------------------------------------------------ worker

class Worker(QtCore.QThread):
    text = QtCore.Signal(str)
    status = QtCore.Signal(str)
    failed = QtCore.Signal(str, str)        # what the chat shows, what goes to the Report view
    finished_turn = QtCore.Signal()

    def __init__(self, agent, doc, prompt, bridge, attachments=None):
        super().__init__()
        self.agent = agent
        self.doc = doc
        self.prompt = prompt
        self.bridge = bridge
        self.attachments = attachments or []

    def run(self):
        try:
            self.agent.ask(self.doc, self.prompt,
                           output=self.text.emit,
                           status=self.status.emit,
                           main_call=self.bridge.call,
                           confirm=lambda t, x: self.bridge.call(lambda: confirm_dialog(t, x)),
                           attachments=self.attachments)
        except Exception as ex:
            self.failed.emit(errors_mod.describe(self.agent.cfg, ex), str(ex) + "\n" + traceback.format_exc(limit=3))
        finally:
            self.finished_turn.emit()


# ------------------------------------------------------------------ chat dock

class ChatDock(QtWidgets.QDockWidget):
    def __init__(self, parent):
        super().__init__("FreeGAD", parent)
        self.setObjectName("FreeGADDock")
        self.bridge = MainBridge()
        self.worker = None
        self.transcript = []       # list of (role, text) shown in the panel
        self.current = None        # assistant text being streamed
        self.history = None        # history_mod.History for the document the panel currently shows
        self._telemetry_noticed = False
        history_mod.cleanup()

        w = QtWidgets.QWidget()
        self.setWidget(w)
        self.setAcceptDrops(True)      # image / PDF files can be dropped anywhere on the panel
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)

        bar = QtWidgets.QHBoxLayout()
        self.doc_label = QtWidgets.QLabel("")
        bar.addWidget(self.doc_label, 1)
        self.auto_cb = QtWidgets.QCheckBox("Auto-approve edits")
        self.auto_cb.setToolTip("Skip confirmation dialogs for write tools (run_python etc.)")
        self.auto_cb.toggled.connect(self.on_auto_toggled)
        bar.addWidget(self.auto_cb)
        for label, fn, tip in (("Settings", self.on_settings, "Provider, API key, model, effort, tokens, MCP server"),
                               ("Memory", self.on_memory, "View / edit what FreeGAD remembers"),
                               ("Reset", self.on_reset, "Start a new conversation for this document")):
            b = QtWidgets.QToolButton()
            b.setText(label)
            b.setToolTip(tip)
            b.clicked.connect(fn)
            bar.addWidget(b)
        lay.addLayout(bar)

        self.view = QtWidgets.QTextBrowser()
        self.view.setOpenExternalLinks(True)
        lay.addWidget(self.view, 1)

        self.pending = []          # attachments waiting to be sent: dicts with kind, media_type, data, name, btn
        self.attach_row = QtWidgets.QWidget()
        self.attach_lay = QtWidgets.QHBoxLayout(self.attach_row)
        self.attach_lay.setContentsMargins(0, 0, 0, 0)
        self.attach_lay.addStretch(1)
        self.attach_row.hide()
        lay.addWidget(self.attach_row)

        self.input = ChatInput()
        self.input.setPlaceholderText("Ask about the model or tell FreeGAD what to change…  "
                                      "(Ctrl+Enter to send · paste or drop images and PDFs)")
        self.input.setMaximumHeight(90)
        self.input.installEventFilter(self)
        self.input.image_pasted.connect(self.add_image)
        self.input.file_dropped.connect(self.add_file)
        lay.addWidget(self.input)

        bottom = QtWidgets.QHBoxLayout()
        self.status = QtWidgets.QLabel("")
        bottom.addWidget(self.status, 1)
        self.attach_btn = QtWidgets.QPushButton("Attach…")
        self.attach_btn.setToolTip("Attach image or PDF files to the next message (or drop them on the panel)")
        self.attach_btn.clicked.connect(self.on_attach)
        bottom.addWidget(self.attach_btn)
        self.send_btn = QtWidgets.QPushButton("Send")
        self.send_btn.clicked.connect(self.on_send)
        bottom.addWidget(self.send_btn)
        lay.addLayout(bottom)

        self.sync_from_config()
        self.refresh_doc_label()
        self.load_history()
        self.show_welcome()

    # -- helpers
    def sync_from_config(self):
        cfg = get_agent().cfg
        self.auto_cb.blockSignals(True)
        self.auto_cb.setChecked(cfg.auto_approve)
        self.auto_cb.blockSignals(False)

    def refresh_doc_label(self):
        d = App.ActiveDocument
        self.doc_label.setText(("<b>%s</b>" % d.Label) if d else "<i>no document open</i>")

    def show_welcome(self):
        cfg = get_agent().cfg
        if not cfg.has_api_key:
            self.append_system("No %s API key set. Open **Settings** (FreeGAD → Settings…), paste the key and Save."
                               % cfg.provider_label)
        else:
            self.append_system(f"FreeGAD {VERSION} · {cfg.provider_label} · {cfg.model} · effort {cfg.effort}"
                               + (" · MCP server on" if cfg.mcp else "")
                               + ". Ask about the active document or tell me what to change.")
            if cfg.telemetry and not self._telemetry_noticed:
                self._telemetry_noticed = True
                self.append_system("Anonymous usage statistics (token counts, timings, hangs - never prompts, "
                                   "code or file names) are collected to improve FreeGAD. Turn off in Settings.")

    def append_system(self, text):
        self.transcript.append(("system", text))
        self.render()

    def load_history(self, force=False):
        """Show the stored transcript of the active document (called when the panel opens or the document changes)."""
        doc = App.ActiveDocument
        h = history_mod.History(doc)
        if self.history is not None and self.history.key == h.key and not force:
            return
        self.history = h
        self.transcript = [(e["role"], e["text"]) for e in h.tail()]
        if self.transcript:
            self.transcript.append(("system", "— earlier conversation restored; %d lines kept in %s —"
                                    % (len(h.entries), h.path)))
        self.render()

    def clear_history(self):
        if self.history is not None:
            self.history.clear()
        self.transcript.clear()
        self.current = None
        self.render()

    # -- rendering (WhatsApp style: assistant left, user right, system notes centred)
    USER_BG, BOT_BG, SYS_FG = "#1f5f4a", "#3a3f46", "#8a9099"

    @staticmethod
    def _md_to_html(md):
        doc = QtGui.QTextDocument()
        if hasattr(doc, "setMarkdown"):
            doc.setMarkdown(md)
        else:
            doc.setPlainText(md)
        html = doc.toHtml()
        m = re.search(r"<body[^>]*>(.*)</body>", html, re.S)
        return m.group(1) if m else html

    def _bubble(self, role, text):
        if role == "system":
            return ('<table width="100%%" cellpadding="2"><tr><td align="center">'
                    '<span style="color:%s; font-size:small;">%s</span></td></tr></table>'
                    % (self.SYS_FG, html_escape(text)))
        body = self._md_to_html(text if role == "assistant" else html_escape(text))
        user = role == "user"
        bg, who = (self.USER_BG, "You") if user else (self.BOT_BG, "FreeGAD")
        bubble = ('<table width="100%%" cellpadding="8" cellspacing="0" bgcolor="%s" style="color:#f2f2f2;">'
                  '<tr><td><span style="font-size:small; color:#c9ced6;"><b>%s</b></span></td></tr>'
                  '<tr><td>%s</td></tr></table>' % (bg, who, body))
        spacer = '<td width="18%"></td>'
        cells = (spacer + "<td>" + bubble + "</td>") if user else ("<td>" + bubble + "</td>" + spacer)
        return '<table width="100%%" cellpadding="0" cellspacing="0"><tr>%s</tr></table><p></p>' % cells

    def render(self):
        parts = [self._bubble(r, t) for r, t in self.transcript]
        if self.current is not None:
            parts.append(self._bubble("assistant", self.current or "…"))
        self.view.setHtml("".join(parts))
        sb = self.view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def eventFilter(self, obj, ev):
        if obj is self.input and ev.type() == QtCore.QEvent.KeyPress:
            if ev.key() in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter) and \
                    ev.modifiers() & QtCore.Qt.ControlModifier:
                self.on_send()
                return True
        return super().eventFilter(obj, ev)

    # -- drag & drop onto the whole panel (the input handles its own drops via ChatInput)
    def dragEnterEvent(self, ev):
        if any(is_attachable(p) for p in local_paths(ev.mimeData())):
            ev.acceptProposedAction()
        else:
            ev.ignore()

    def dragMoveEvent(self, ev):
        self.dragEnterEvent(ev)

    def dropEvent(self, ev):
        paths = [p for p in local_paths(ev.mimeData()) if is_attachable(p)]
        if not paths:
            ev.ignore()
            return
        ev.acceptProposedAction()
        for p in paths:
            self.add_file(p)
        self.input.setFocus()

    # -- attachments
    def _add_pending(self, kind, media_type, data, name, btn):
        entry = {"kind": kind, "media_type": media_type, "data": data, "name": name, "btn": btn}
        btn.clicked.connect(lambda: self.remove_attachment(entry))
        self.pending.append(entry)
        self.attach_lay.insertWidget(self.attach_lay.count() - 1, btn)
        self.attach_row.show()

    def add_image(self, img):
        enc = encode_image(img)
        if enc is None:
            self.append_system("Could not read the pasted image.")
            return
        btn = QtWidgets.QToolButton()
        btn.setIcon(QtGui.QIcon(QtGui.QPixmap.fromImage(
            img.scaled(44, 44, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation))))
        btn.setIconSize(QtCore.QSize(44, 44))
        btn.setToolTip("%d×%d image - click to remove" % (img.width(), img.height()))
        self._add_pending("image", enc[0], enc[1], None, btn)

    def add_pdf(self, path):
        name = os.path.basename(path)
        try:
            size = os.path.getsize(path)
            if size > MAX_PDF_BYTES:
                self.append_system("%s is %.1f MB; PDFs over %d MB cannot be sent." %
                                   (name, size / 1048576.0, MAX_PDF_BYTES // 1048576))
                return
            with open(path, "rb") as f:
                raw = f.read()
        except Exception as ex:
            self.append_system("Could not read %s: %s" % (name, ex))
            return
        if not raw.startswith(b"%PDF"):
            self.append_system("%s does not look like a PDF file." % name)
            return
        btn = QtWidgets.QToolButton()
        btn.setIcon(self.style().standardIcon(QtWidgets.QStyle.SP_FileIcon))
        btn.setIconSize(QtCore.QSize(28, 28))
        btn.setToolButtonStyle(QtCore.Qt.ToolButtonTextUnderIcon)
        btn.setText(name if len(name) <= 18 else name[:15] + "…")
        btn.setToolTip("%s (%.1f MB) - click to remove" % (name, size / 1048576.0))
        self._add_pending("pdf", "application/pdf", base64.b64encode(raw).decode("ascii"), name, btn)

    def add_file(self, path):
        """Attach a local image or PDF file (from a drop, a paste or the Attach… button)."""
        low = path.lower()
        if low.endswith(PDF_EXTS):
            self.add_pdf(path)
        elif low.endswith(IMAGE_EXTS):
            img = QtGui.QImage(path)
            if img.isNull():
                self.append_system("Could not read image %s." % path)
            else:
                self.add_image(img)
        else:
            self.append_system("Only images and PDF files can be attached (%s)." % path)

    def on_attach(self):
        paths, _f = QtWidgets.QFileDialog.getOpenFileNames(self, "Attach files", "", FILE_FILTER)
        for p in paths or []:
            self.add_file(p)
        self.input.setFocus()

    def remove_attachment(self, entry):
        if entry in self.pending:
            self.pending.remove(entry)
        entry["btn"].deleteLater()
        if not self.pending:
            self.attach_row.hide()

    def clear_attachments(self):
        for e in list(self.pending):
            self.remove_attachment(e)

    # -- actions
    def on_auto_toggled(self, on):
        config_mod.save_settings(auto_approve=on)
        reload_config()

    def on_settings(self):
        run_dialog(SettingsDialog(self))

    def on_memory(self):
        run_dialog(MemoryDialog(self))

    def on_reset(self):
        get_agent().reset(App.ActiveDocument)
        self.transcript.clear()
        self.current = None
        self.refresh_doc_label()
        self.render()
        self.append_system("Conversation reset; the document snapshot will be re-read on the next question. "
                           "(Saved history is kept - clear it from Memory… if needed.)")

    def on_send(self):
        if self.worker is not None and self.worker.isRunning():
            return
        text = self.input.toPlainText().strip()
        attachments = [(e["media_type"], e["data"], e["name"]) for e in self.pending]
        if not text and not attachments:
            return
        if mcp_mod.call_in_flight():
            self.append_system("Claude Code is running a tool through the MCP server - send the question again when it finishes.")
            return
        cfg = reload_config()
        if not cfg.has_api_key:
            self.append_system("No %s API key set - opening Settings…" % cfg.provider_label)
            run_dialog(SettingsDialog(self))
            cfg = reload_config()
            if not cfg.has_api_key:
                self.append_system("Still no API key - the question was not sent. Open **Settings** (FreeGAD → "
                                   "Settings…), paste the key of the provider you use and Save.")
                return
        self.input.clear()
        self.clear_attachments()
        self.refresh_doc_label()
        self.load_history()            # switch transcript if the active document changed
        shown = text
        if attachments:
            n_img = sum(1 for mt, _d, _n in attachments if mt != "application/pdf")
            pdfs = [n or "document.pdf" for mt, _d, n in attachments if mt == "application/pdf"]
            bits = []
            if n_img:
                bits.append("%d image%s" % (n_img, "" if n_img == 1 else "s"))
            if pdfs:
                bits.append("PDF: " + ", ".join(pdfs))
            marker = "[attached: " + "; ".join(bits) + "]"
            shown = (text + "\n" + marker) if text else marker
        self.transcript.append(("user", shown))
        if self.history is not None:
            self.history.append("user", shown)
        self.current = ""
        self.render()
        self.send_btn.setEnabled(False)
        self.status.setText("Thinking…")
        mcp_mod.chat_busy = True       # an external tool call must not interleave with this turn

        self.worker = Worker(get_agent(), App.ActiveDocument, text, self.bridge, attachments)
        self.worker.text.connect(self.on_text)
        self.worker.status.connect(self.status.setText)
        self.worker.failed.connect(self.on_failed)
        self.worker.finished_turn.connect(self.on_done)
        self.worker.start()

    def on_text(self, t):
        if self.current is None:
            self.current = ""
        self.current += t
        self.render()

    def on_failed(self, shown, log):
        App.Console.PrintError("FreeGAD: " + log + "\n")
        self.current = (self.current or "") + "\n\n**Error:** " + shown

    def on_done(self):
        mcp_mod.chat_busy = False
        if self.current is not None:
            self.transcript.append(("assistant", self.current))
            if self.history is not None:
                self.history.append("assistant", self.current)
            self.current = None
        self.render()
        self.status.setText("")
        self.send_btn.setEnabled(True)
        self.input.setFocus()


def show_chat():
    global _dock
    mw = main_window()
    if _dock is None:
        _dock = ChatDock(mw)
        mw.addDockWidget(QtCore.Qt.RightDockWidgetArea, _dock)
    _dock.show()
    _dock.raise_()
    _dock.refresh_doc_label()
    _dock.load_history()
    _dock.input.setFocus()
    return _dock
