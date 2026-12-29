# -*- coding: utf-8 -*-
"""Workspace state: (de)serialization, undo/redo, project-file and JSON save/load."""
from javax.swing import JFileChooser, JOptionPane, SwingUtilities
from java.awt import Color
from collections import deque
import json
import time
import uuid
import zlib
import base64 as py_base64

from allinmapping.constants import MAX_TOTAL_STORED_RESPONSE_BYTES, UNDO_STACK_DEPTH
from allinmapping.model import MindMapNode, RestoredHttpService, RestoredReqRes


LEGACY_STATE_KEY = "MindMapProjectState"
WORKSPACE_INDEX_KEY = "MindMapWorkspaceIndex"
WORKSPACE_STATE_PREFIX = "MindMapWorkspaceState_"
ACTIVE_WORKSPACE_KEY = "MindMapActiveWorkspaceId"
STATE_COMPRESSION_PREFIX = "AIMGZ:"


class PersistenceMixin(object):
    """Workspace state: (de)serialization, undo/redo, project-file and JSON save/load."""

    # ---- workspace slot storage -----------------------------------------
    # Burp's Python (legacy Extender) API only offers global extension
    # settings, with no per-Burp-project storage. Instead of one global
    # workspace blob (which made a new Burp project auto-load the previous
    # project's map and then merge both together on autosave), each saved
    # workspace lives in its own slot and only the active slot is loaded.
    # Starting a new workspace creates a fresh slot and keeps the old one.

    def init_workspace_storage(self):
        self.workspace_index = {}
        self.active_workspace_id = None
        self._start_new_slot_on_first_save = False
        try:
            raw_index = self.callbacks.loadExtensionSetting(WORKSPACE_INDEX_KEY)
            if raw_index:
                loaded = json.loads(raw_index)
                if isinstance(loaded, dict):
                    self.workspace_index = loaded
            self.active_workspace_id = self.callbacks.loadExtensionSetting(ACTIVE_WORKSPACE_KEY)

            # One-time migration of the old single global state key.
            legacy_raw = self.callbacks.loadExtensionSetting(LEGACY_STATE_KEY)
            if legacy_raw and not self.workspace_index:
                try:
                    legacy_state = self._decode_state(legacy_raw)
                    slot_id = "ws-" + str(uuid.uuid4())
                    self._write_workspace_state(slot_id, legacy_state)
                    self.workspace_index[slot_id] = self._build_workspace_meta(slot_id, legacy_state)
                    self.active_workspace_id = slot_id
                    self._persist_workspace_index()
                    self.callbacks.saveExtensionSetting(ACTIVE_WORKSPACE_KEY, slot_id)
                except Exception as e:
                    self.callbacks.printError("Failed to migrate legacy workspace: " + str(e))

            if not self.active_workspace_id or self.active_workspace_id not in self.workspace_index:
                slot_id = "ws-" + str(uuid.uuid4())
                self.active_workspace_id = slot_id
                self.workspace_index[slot_id] = {
                    "name": "Workspace",
                    "updated": "",
                    "hosts": [],
                    "feature_count": 0
                }
                self._persist_workspace_index()
                self.callbacks.saveExtensionSetting(ACTIVE_WORKSPACE_KEY, slot_id)
        except Exception as e:
            self.callbacks.printError("Failed to initialize workspace storage: " + str(e))

    def _ensure_workspace_storage(self):
        if not hasattr(self, 'workspace_index') or self.workspace_index is None:
            self.init_workspace_storage()
        if not getattr(self, 'active_workspace_id', None):
            self.init_workspace_storage()

    def _workspace_state_key(self, slot_id):
        return WORKSPACE_STATE_PREFIX + unicode(slot_id)

    def _encode_state(self, state):
        """JSON-serialize a workspace, zlib+base64 compressing when possible.

        Payload samples make the raw JSON large; compressing shrinks what gets
        stored in Burp's extension settings (and its project/user config).
        Old plain-JSON values remain readable via _decode_state().
        """
        json_string = json.dumps(state)
        try:
            compressed = py_base64.b64encode(zlib.compress(json_string.encode("utf-8")))
            return STATE_COMPRESSION_PREFIX + compressed
        except Exception:
            return json_string

    def _decode_state(self, raw):
        if isinstance(raw, unicode):
            text = raw
        else:
            text = unicode(raw)
        if text.startswith(STATE_COMPRESSION_PREFIX):
            encoded = text[len(STATE_COMPRESSION_PREFIX):].encode("ascii")
            decompressed = zlib.decompress(py_base64.b64decode(encoded))
            return json.loads(decompressed.decode("utf-8"))
        return json.loads(text)

    def _write_workspace_state(self, slot_id, state):
        self.callbacks.saveExtensionSetting(self._workspace_state_key(slot_id), self._encode_state(state))

    def _read_workspace_state(self, slot_id):
        raw = self.callbacks.loadExtensionSetting(self._workspace_state_key(slot_id))
        if not raw:
            return None
        return self._decode_state(raw)

    # ---- bounded payload store ------------------------------------------
    # Request/response bytes are kept centrally by node id so metadata-only
    # undo snapshots can be re-attached, and so a global response budget can
    # evict the oldest response bodies instead of growing until Burp OOMs.

    def init_payload_store(self):
        self._node_payloads = {}
        self._payload_total_response_bytes = 0
        self._payload_lru = deque()
        self._payload_stamp = 0
        self._response_intern_cache = {}

    def _ensure_payload_store(self):
        if not hasattr(self, '_node_payloads') or self._node_payloads is None:
            self.init_payload_store()

    def _reset_payload_store(self):
        self.init_payload_store()

    def _payload_hash_value(self, data):
        if not data:
            return 0
        try:
            return hash(data.tostring())
        except Exception:
            try:
                return hash(data)
            except Exception:
                return len(data)

    def _intern_response_bytes(self, data):
        """Share identical response byte buffers (SPA shells, 404s, etc.)."""
        if not data:
            return data
        if not hasattr(self, '_response_intern_cache') or self._response_intern_cache is None:
            self._response_intern_cache = {}
        cache = self._response_intern_cache
        key = (len(data), self._payload_hash_value(data))
        existing = cache.get(key)
        try:
            same = existing is not None and existing == data
        except Exception:
            same = False
        if same:
            return existing
        if len(cache) >= 512:
            cache.clear()
        cache[key] = data
        return data

    def register_node_payloads(self, node):
        """Index a node's payloads and enforce the global response budget."""
        self._ensure_payload_store()
        old = self._node_payloads.get(node.id)
        if old:
            self._payload_total_response_bytes -= old.get("size", 0)
        size = 0
        seen = set()
        reqs = list(node.method_requests.values())
        if node.linked_request is not None:
            reqs.append(node.linked_request)
        for rr in reqs:
            if rr is None or id(rr) in seen:
                continue
            seen.add(id(rr))
            try:
                res = rr.getResponse()
            except Exception:
                res = None
            if res:
                size += len(res)
        self._payload_stamp += 1
        entry = {
            "method_requests": node.method_requests,
            "linked": node.linked_request,
            "size": size,
            "stamp": self._payload_stamp
        }
        self._node_payloads[node.id] = entry
        self._payload_total_response_bytes += size
        self._payload_lru.append((node.id, entry["stamp"]))
        self._enforce_payload_budget()

    def register_payloads_tree(self, node):
        self._ensure_payload_store()
        if node is None:
            return
        if getattr(node, 'method_requests', None) or node.linked_request is not None:
            self.register_node_payloads(node)
        for child in node.children:
            self.register_payloads_tree(child)

    def _enforce_payload_budget(self):
        while self._payload_total_response_bytes > MAX_TOTAL_STORED_RESPONSE_BYTES and self._payload_lru:
            nid, stamp = self._payload_lru.popleft()
            entry = self._node_payloads.get(nid)
            if not entry or entry.get("stamp") != stamp:
                continue
            seen = set()
            reqs = list(entry["method_requests"].values())
            if entry.get("linked") is not None:
                reqs.append(entry["linked"])
            for rr in reqs:
                if rr is None or id(rr) in seen:
                    continue
                seen.add(id(rr))
                try:
                    if rr.getResponse():
                        rr.res = None
                except Exception:
                    pass
            self._payload_total_response_bytes -= entry.get("size", 0)
            entry["size"] = 0

    def _persist_workspace_index(self):
        self.callbacks.saveExtensionSetting(WORKSPACE_INDEX_KEY, json.dumps(self.workspace_index))

    def _build_workspace_meta(self, slot_id, state, name=None):
        existing = self.workspace_index.get(slot_id, {}) if hasattr(self, 'workspace_index') else {}
        hosts = sorted([unicode(h) for h in state.get("targets", {}).keys()])
        if not name:
            name = existing.get("name")
        if not name or name == "Workspace":
            if hosts:
                name = hosts[0] if len(hosts) == 1 else u"{0} (+{1})".format(hosts[0], len(hosts) - 1)
            else:
                name = existing.get("name") or u"Workspace"
        return {
            "name": unicode(name),
            "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "hosts": hosts,
            "feature_count": len(state.get("features", []))
        }

    def _has_workspace_data(self):
        return bool(getattr(self, 'target_roots', None) or
                    getattr(self, 'features', None) or
                    getattr(self, 'custom_mappings', None))

    def prepare_fresh_start_without_autoload(self):
        """Protect the previously saved workspace when Auto-load is off.

        The active slot still points at the last used workspace. If this
        session starts without loading it, the first save must create a new
        slot instead of overwriting the previous project's saved data.
        """
        self._ensure_workspace_storage()
        old_id = self.active_workspace_id
        meta = self.workspace_index.get(old_id, {})
        raw = self.callbacks.loadExtensionSetting(self._workspace_state_key(old_id))
        if raw is not None or meta.get("hosts"):
            self._start_new_slot_on_first_save = True
        else:
            self._start_new_slot_on_first_save = False

    def new_workspace(self, name=None):
        self._ensure_workspace_storage()
        self._start_new_slot_on_first_save = False
        slot_id = "ws-" + str(uuid.uuid4())
        if not name:
            name = u"Project " + unicode(time.strftime("%Y-%m-%d %H:%M", time.localtime()))
        self.workspace_index[slot_id] = {
            "name": unicode(name),
            "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "hosts": [],
            "feature_count": 0
        }
        self.active_workspace_id = slot_id
        self._persist_workspace_index()
        self.callbacks.saveExtensionSetting(ACTIVE_WORKSPACE_KEY, slot_id)
        return slot_id

    def _current_burp_project_hosts(self):
        hosts = set()
        try:
            history = list(self.callbacks.getProxyHistory())
        except Exception:
            return hosts
        for item in history:
            try:
                # getHttpService() is far cheaper than analyzeRequest() and is
                # enough to identify the host; only fall back when missing.
                svc = item.getHttpService()
                if svc and svc.getHost():
                    hosts.add(unicode(svc.getHost()).lower())
                    continue
            except Exception:
                pass
            try:
                info = self.helpers.analyzeRequest(item)
                if info and info.getUrl():
                    hosts.add(unicode(info.getUrl().getHost()).lower())
            except Exception:
                pass
        return hosts

    def _workspace_matches_current_project(self, state):
        saved_hosts = set([unicode(h).lower() for h in state.get("targets", {}).keys()])
        if not saved_hosts:
            # A workspace with only features/custom mappings has nothing that
            # can be matched to this Burp project's traffic - ask instead of
            # silently carrying it over. A completely empty workspace is fine.
            return not state.get("features") and not state.get("custom_mappings")
        project_hosts = self._current_burp_project_hosts()
        if not project_hosts:
            # Either a brand-new Burp project or a project with no proxy
            # history yet - ask instead of silently mixing maps.
            return False
        return bool(saved_hosts & project_hosts)

    def _prompt_startup_workspace_choice(self, slot_id, state):
        meta = self.workspace_index.get(slot_id, {})
        hosts = meta.get("hosts") or list(state.get("targets", {}).keys())
        if hosts:
            hosts_str = u", ".join(hosts[:5])
            if len(hosts) > 5:
                hosts_str += u" (+{0} more)".format(len(hosts) - 5)
        else:
            hosts_str = u"none"
        msg = (u"A saved workspace from a previous session/project was found:\n\n"
               u"  Name: {0}\n"
               u"  Targets: {1}\n"
               u"  Features: {2}\n\n"
               u"It does not match any proxy traffic found in this Burp project, so loading it "
               u"automatically could mix two different projects together.\n\n"
               u"Load it into this project, start a new empty workspace (the saved workspace "
               u"is kept under Saved Workspaces), or choose another saved workspace?").format(
                   meta.get("name", u"Workspace"), hosts_str,
                   meta.get("feature_count", len(state.get("features", []))))
        options = [u"Load Saved Workspace", u"Start New Workspace", u"Choose Another Saved Workspace..."]
        try:
            choice = JOptionPane.showOptionDialog(
                self.mainPanel, msg, "Saved Workspace Found",
                JOptionPane.DEFAULT_OPTION, JOptionPane.QUESTION_MESSAGE,
                None, options, options[1]
            )
        except Exception:
            choice = 1
        if choice == 0:
            return "load"
        if choice == 2:
            return "choose"
        return "new"

    def open_saved_workspaces_dialog(self, event=None):
        self._ensure_workspace_storage()
        items = sorted(self.workspace_index.items(),
                       key=lambda kv: kv[1].get("updated", ""), reverse=True)
        options = []
        slot_by_label = {}
        for slot_id, meta in items:
            hosts = meta.get("hosts") or []
            if hosts:
                hosts_str = u", ".join(hosts[:3])
                if len(hosts) > 3:
                    hosts_str += u" (+{0})".format(len(hosts) - 3)
            else:
                hosts_str = u"no targets"
            base_label = u"{0}  |  {1}  |  {2} feature(s)  |  saved {3}".format(
                meta.get("name", u"Workspace"), hosts_str,
                meta.get("feature_count", 0), meta.get("updated") or u"never")
            label = base_label
            suffix = 2
            while label in slot_by_label:
                label = u"{0}  [#{1}]".format(base_label, suffix)
                suffix += 1
            options.append(label)
            slot_by_label[label] = slot_id
        new_label = u"[+] New Empty Workspace"
        delete_label = u"[-] Delete a Saved Workspace..."
        options.append(new_label)
        options.append(delete_label)
        if not options:
            return
        choice = JOptionPane.showInputDialog(
            self.mainPanel,
            u"Select a saved workspace to load/manage:",
            u"Saved Workspaces",
            JOptionPane.QUESTION_MESSAGE, None, options, options[0]
        )
        if choice is None:
            return
        if choice == new_label:
            self.clear_project_state(event=None, confirm=False)
            if event:
                JOptionPane.showMessageDialog(self.mainPanel, "Started a new empty workspace. The previous workspace was kept.")
            return
        if choice == delete_label:
            delete_options = [o for o in options if o != new_label and o != delete_label]
            if not delete_options:
                return
            del_choice = JOptionPane.showInputDialog(
                self.mainPanel, u"Select the saved workspace to delete:",
                u"Delete Saved Workspace", JOptionPane.QUESTION_MESSAGE,
                None, delete_options, delete_options[0]
            )
            if not del_choice:
                return
            del_slot = slot_by_label.get(del_choice)
            if not del_slot:
                return
            if del_slot == self.active_workspace_id:
                JOptionPane.showMessageDialog(self.mainPanel,
                    "Cannot delete the currently active workspace. Switch to another workspace first.")
                return
            confirm = JOptionPane.showConfirmDialog(
                self.mainPanel,
                u"Delete saved workspace \"{0}\"?".format(self.workspace_index.get(del_slot, {}).get("name", u"Workspace")),
                u"Delete Saved Workspace", JOptionPane.YES_NO_OPTION
            )
            if confirm != JOptionPane.YES_OPTION:
                return
            self.callbacks.saveExtensionSetting(self._workspace_state_key(del_slot), None)
            self.workspace_index.pop(del_slot, None)
            self._persist_workspace_index()
            if event:
                JOptionPane.showMessageDialog(self.mainPanel, "Saved workspace deleted.")
            return
        slot_id = slot_by_label.get(choice)
        if slot_id:
            self.load_project_state(event=event, slot_id=slot_id)

    # ---- JSON export / import -------------------------------------------

    def export_workspace_json(self, event=None):
        if not self._has_workspace_data():
            if event:
                JOptionPane.showMessageDialog(self.mainPanel, "No workspace data to export.")
            return

        chooser = JFileChooser()
        chooser.setDialogTitle("Export Workspace JSON File")
        if chooser.showSaveDialog(self.mainPanel) == JFileChooser.APPROVE_OPTION:
            filepath = chooser.getSelectedFile().getAbsolutePath()
            if not filepath.endswith(".json"): filepath += ".json"
            try:
                state_dict = self.get_full_state()
                with open(filepath, 'w') as f:
                    json.dump(state_dict, f, indent=4)
                if event:
                    JOptionPane.showMessageDialog(self.mainPanel, "Workspace exported to JSON successfully!")
            except Exception as e:
                self.callbacks.printError("Failed to export JSON: " + str(e))
                if event:
                    JOptionPane.showMessageDialog(self.mainPanel, "Failed to export JSON: " + str(e))

    def import_workspace_json(self, event=None):
        chooser = JFileChooser()
        chooser.setDialogTitle("Import Workspace JSON File")
        if chooser.showOpenDialog(self.mainPanel) == JFileChooser.APPROVE_OPTION:
            filepath = chooser.getSelectedFile().getAbsolutePath()
            try:
                with open(filepath, 'r') as f:
                    data = json.load(f)
                if event and self._has_workspace_data():
                    confirm = JOptionPane.showConfirmDialog(
                        self.mainPanel,
                        "Replace the workspace currently shown with the imported JSON file?\n\n"
                        "The current workspace is saved and kept under File > Saved Workspaces... "
                        "and the imported data is saved as a separate workspace.",
                        "Import Workspace JSON", JOptionPane.YES_NO_OPTION
                    )
                    if confirm != JOptionPane.YES_OPTION:
                        return
                self._ensure_workspace_storage()
                file_name = filepath.replace("\\", "/").split("/")[-1]
                if file_name.lower().endswith(".json"):
                    file_name = file_name[:-5]
                if self._has_workspace_data():
                    # Preserve the workspace currently in memory in its own
                    # slot and save the imported project into a fresh slot.
                    self.save_project_state(silent=True)
                    self.new_workspace(name=file_name or None)
                elif getattr(self, '_start_new_slot_on_first_save', False):
                    # Auto-load was off: never overwrite the previous saved
                    # slot with imported data; store it in a fresh slot.
                    self.new_workspace(name=file_name or None)
                else:
                    meta = self.workspace_index.get(self.active_workspace_id, {})
                    if not meta.get("hosts"):
                        meta["name"] = file_name or meta.get("name", u"Imported Workspace")
                        self.workspace_index[self.active_workspace_id] = meta
                        self._persist_workspace_index()
                self.apply_state(data)
                self.undo_stack = []
                self.redo_stack = []
                self.live_processed_urls = set()
                self.set_zoom(1.0)
                if self._has_workspace_data():
                    self.save_project_state(silent=True)
                if event:
                    JOptionPane.showMessageDialog(self.mainPanel, "Workspace imported from JSON successfully!")
            except Exception as e:
                self.callbacks.printError("Failed to import JSON: " + str(e))
                if event:
                    JOptionPane.showMessageDialog(self.mainPanel, "Failed to import JSON: " + str(e))

    # ---- save / load ----------------------------------------------------

    def save_project_state(self, event=None, silent=False):
        if not self._has_workspace_data(): return
        try:
            self._ensure_workspace_storage()
            if getattr(self, '_start_new_slot_on_first_save', False):
                # Auto-load was off and this session started empty: give the
                # new project its own slot so the previous saved workspace is
                # not overwritten.
                self.new_workspace()
            state_dict = self.get_full_state()
            slot_id = self.active_workspace_id
            self._write_workspace_state(slot_id, state_dict)
            self.workspace_index[slot_id] = self._build_workspace_meta(slot_id, state_dict)
            self._persist_workspace_index()
            self._dirty_since_save = False
            self.last_saved_at = time.strftime("%H:%M:%S", time.localtime())
            self.update_last_saved_label()
            if not silent and event:
                JOptionPane.showMessageDialog(self.mainPanel, "Workspace saved to global Burp settings successfully!")
        except Exception as e:
            self.callbacks.printError("Failed to save state: " + str(e))
            if not silent and event:
                JOptionPane.showMessageDialog(self.mainPanel, "Failed to save: " + str(e))

    def update_last_saved_label(self):
        if not hasattr(self, 'last_saved_label'): return
        text = "Last saved: " + self.last_saved_at if self.last_saved_at else "Last saved: never"
        SwingUtilities.invokeLater(lambda: self.last_saved_label.setText(text))

    def load_project_state(self, event=None, startup=False, slot_id=None):
        try:
            self._ensure_workspace_storage()
            target_slot = slot_id if slot_id else self.active_workspace_id
            data = self._read_workspace_state(target_slot)
            if data is not None:
                if startup:
                    if not self._workspace_matches_current_project(data):
                        choice = self._prompt_startup_workspace_choice(target_slot, data)
                        if choice == "new":
                            self.new_workspace()
                            self.callbacks.printOutput(
                                "AllInMapping: started a new empty workspace; previous saved workspace kept.")
                            return False
                        elif choice == "choose":
                            # If the picker is dismissed (or only manages
                            # workspaces without loading one), the active slot
                            # still points at the previous project's saved
                            # workspace. Protect it: the first save of this
                            # session must go into a fresh slot.
                            # load_project_state()/new_workspace() reset this
                            # flag when a workspace is actually loaded or
                            # started.
                            self._start_new_slot_on_first_save = True
                            self.open_saved_workspaces_dialog(None)
                            return False
                elif event and self._has_workspace_data():
                    confirm = JOptionPane.showConfirmDialog(
                        self.mainPanel,
                        "Replace the current workspace with the saved workspace?",
                        "Load Workspace", JOptionPane.YES_NO_OPTION
                    )
                    if confirm != JOptionPane.YES_OPTION:
                        return False
                if target_slot != self.active_workspace_id and self._has_workspace_data():
                    # Switching to a different saved workspace: persist any
                    # unsaved changes in the workspace being left behind so
                    # they are not lost when apply_state() replaces it.
                    self.save_project_state(silent=True)
                self.apply_state(data)
                self.active_workspace_id = target_slot
                self._start_new_slot_on_first_save = False
                self.callbacks.saveExtensionSetting(ACTIVE_WORKSPACE_KEY, target_slot)
                self.undo_stack = []
                self.redo_stack = []
                self.live_processed_urls = set()
                self._dirty_since_save = False
                self.set_zoom(1.0)
                if event:
                    meta = self.workspace_index.get(target_slot, {})
                    JOptionPane.showMessageDialog(
                        self.mainPanel,
                        u"Workspace \"{0}\" loaded successfully!".format(meta.get("name", u"Workspace")))
                return True
            else:
                if event:
                    JOptionPane.showMessageDialog(self.mainPanel, "No saved workspace found.")
                return False
        except Exception as e:
            self.callbacks.printError("Failed to restore Workspace: " + str(e))
            if event:
                JOptionPane.showMessageDialog(self.mainPanel, "Failed to load Workspace: " + str(e))
            return False

    def clear_project_state(self, event=None, confirm=True):
        # Prevent accidental wipes with a confirmation dialog
        if event and confirm:
            confirm_val = JOptionPane.showConfirmDialog(
                self.mainPanel,
                "Start a new empty project?\n\n"
                "The map and features will be cleared from the current view. "
                "The current saved workspace is kept separately and can be reopened from "
                "File > Saved Workspaces...",
                "New Project / Clear Workspace",
                JOptionPane.YES_NO_OPTION
            )
            if confirm_val != JOptionPane.YES_OPTION:
                return

        try:
            self._ensure_workspace_storage()
            if hasattr(self, 'cancel_scope_load'):
                self.cancel_scope_load()
            # Keep the previous project's saved slot intact; start saving a
            # new project into a brand-new slot.
            old_id = self.active_workspace_id
            if self._has_workspace_data():
                self.save_project_state(silent=True)
            elif old_id in self.workspace_index and not self.workspace_index[old_id].get("hosts"):
                self.workspace_index.pop(old_id, None)
                self.callbacks.saveExtensionSetting(self._workspace_state_key(old_id), None)
            self.new_workspace()

            # Reset the local extension state
            self.target_roots = {}
            if hasattr(self, 'tabbed_pane'):
                self.tabbed_pane.removeAll()
            self.activeRoot = None
            self.relationships = []

            self.features = []
            self.visible_features = []
            self.recorded_reqs = []
            self.is_recording_feature = False
            self.selected_feature_req = None
            self.editing_feature = None
            self.selected_nodes = set()
            self.selected_method = None
            self.selected_relation = None
            self.live_processed_urls = set()
            self._noisy_404_hosts = {}
            self._noisy_404_skipped_total = 0

            # A new project starts clean: old custom columns and body-mapping
            # rules must not leak into it (the previous workspace keeps its
            # own copies in its saved slot).
            self.custom_columns = []
            self.custom_mappings = []

            if hasattr(self, 'clear_should_show_cache'):
                self.clear_should_show_cache()

            self.undo_stack = []
            self.redo_stack = []
            self._reset_payload_store()
            self._dirty_since_save = False

            # 3. Reset the UI Table
            if hasattr(self, 'table_model'):
                self.table_model.setRowCount(0)
                self.table_model.row_data_map = []
                self.table_model.setColumnCount(0)
                for c in self.table_model.base_cols + self.custom_columns:
                    self.table_model.addColumn(c)
                if hasattr(self, 'apply_grid_renderer'):
                    self.apply_grid_renderer()

            if hasattr(self, 'features_reqs_model'):
                self.features_reqs_model.current_feature = None
            if hasattr(self, 'close_feature_note'):
                self.close_feature_note()
            if hasattr(self, 'sync_record_button'):
                self.sync_record_button()
            if hasattr(self, 'update_features_master_table'):
                self.update_features_master_table()
            if hasattr(self, 'update_features_detail_table'):
                self.update_features_detail_table()
            if hasattr(self, 'tabbed_pane'):
                self.tabbed_pane.revalidate()
                self.tabbed_pane.repaint()

            if hasattr(self, 'update_toolbar'):
                self.update_toolbar()

            self.last_saved_at = None
            self.update_last_saved_label()

            if event:
                JOptionPane.showMessageDialog(self.mainPanel,
                    "New project workspace ready! The previous workspace was kept under File > Saved Workspaces...")
        except Exception as e:
            self.callbacks.printError("Failed to clear Workspace: " + str(e))

    def get_full_state(self, include_payloads=True):
        """Serialize the workspace.

        include_payloads=False produces a metadata-only snapshot for the
        undo/redo stacks: no base64 request/response blobs are copied, so
        10k-node edits stay cheap. apply_state() re-attaches live payloads
        from the node-id payload store.
        """
        ctx = {"blobs": {}, "blob_index": {}, "include_payloads": include_payloads}
        targets_state = {}
        for host, root in self.target_roots.items():
            targets_state[host] = self.serialize_node(root, ctx)
        state = {
            "targets": targets_state,
            "relationships": list(self.relationships),
            "custom_columns": list(self.custom_columns),
            "custom_mappings": list(self.custom_mappings),
            "features": list(self.features),
            "state_version": 2
        }
        if include_payloads:
            state["blobs"] = ctx["blobs"]
        else:
            state["metadata_only"] = True
        return state

    def apply_state(self, state):
        metadata_only = bool(state.get("metadata_only", False))
        blobs = state.get("blobs") or {}
        if not metadata_only:
            # Loading a saved/imported workspace replaces every payload; free
            # the previous workspace's payload store before restoring.
            self._reset_payload_store()
        else:
            self._ensure_payload_store()
        decoded_blobs = {}
        self.target_roots = {}
        self.tabbed_pane.removeAll()
        self.activeRoot = None
        self.custom_columns = state.get("custom_columns", [])
        self.custom_mappings = state.get("custom_mappings", [])
        self.features = state.get("features", [])
        for f in self.features:
            if "tested" not in f:
                f["tested"] = False
            if "tested_at" not in f:
                f["tested_at"] = u""

        if hasattr(self, 'features_reqs_model'):
            self.features_reqs_model.current_feature = None
        self.selected_feature_req = None
        # Drop any recording buffer/note editor from the workspace being
        # replaced so captured requests cannot leak into the loaded project.
        self.recorded_reqs = []
        self.is_recording_feature = False
        self.editing_feature = None
        if hasattr(self, 'feature_note_scroll'):
            self.feature_note_scroll.setVisible(False)
        if hasattr(self, 'sync_record_button'):
            self.sync_record_button()

        if hasattr(self, 'table_model'):
            self.table_model.setColumnCount(0)
            for c in self.table_model.base_cols + self.custom_columns:
                self.table_model.addColumn(c)

        for host, root_data in state.get("targets", {}).items():
            root_node = self.deserialize_node(root_data, None, blobs, decoded_blobs)
            self.add_target_tab(host, root_node)

        self.relationships = state.get("relationships", [])
        self.selected_nodes = set()
        self.selected_method = None
        
        if hasattr(self, 'update_toolbar'):
            self.update_toolbar()

        if hasattr(self, 'features_master_model'):
            self.update_features_master_table()
        if hasattr(self, 'update_features_detail_table'):
            self.update_features_detail_table()

        if hasattr(self, 'gridTable'):
            self.apply_grid_renderer()

        self._dirty_since_save = True
        if self.activeRoot:
            self.auto_arrange(None)

    def save_state(self):
        state = self.get_full_state(include_payloads=False)
        self.undo_stack.append(state)
        if len(self.undo_stack) > UNDO_STACK_DEPTH: self.undo_stack.pop(0)
        self.redo_stack = []
        self._dirty_since_save = True

    def undo(self, event=None):
        if not self.undo_stack: return
        self.redo_stack.append(self.get_full_state(include_payloads=False))
        if len(self.redo_stack) > UNDO_STACK_DEPTH: self.redo_stack.pop(0)
        prev_state = self.undo_stack.pop()
        self.apply_state(prev_state)

    def redo(self, event=None):
        if not self.redo_stack: return
        self.undo_stack.append(self.get_full_state(include_payloads=False))
        if len(self.undo_stack) > UNDO_STACK_DEPTH: self.undo_stack.pop(0)
        next_state = self.redo_stack.pop()
        self.apply_state(next_state)

    def serialize_color(self, c):
        if not c: return None
        return "#{:02x}{:02x}{:02x}{:02x}".format(c.getRed(), c.getGreen(), c.getBlue(), c.getAlpha())

    def deserialize_color(self, hex_str):
        if not hex_str: return None
        r = int(hex_str[1:3], 16)
        g = int(hex_str[3:5], 16)
        b = int(hex_str[5:7], 16)
        a = int(hex_str[7:9], 16) if len(hex_str) == 9 else 255
        return Color(r, g, b, a)

    def _store_blob(self, ctx, reqRes):
        """Return a blob id for reqRes, deduplicating identical payloads.

        Identical response/request byte pairs are stored once in ctx["blobs"]
        and referenced by nodes, instead of being base64-encoded per node.
        """
        req = reqRes.getRequest()
        res = reqRes.getResponse()
        svc = reqRes.getHttpService()
        svc_data = None
        if svc:
            try:
                svc_data = {"host": svc.getHost(), "port": svc.getPort(), "protocol": svc.getProtocol()}
            except Exception:
                svc_data = None
        key = (
            len(req) if req else 0, self._payload_hash_value(req),
            len(res) if res else 0, self._payload_hash_value(res),
            unicode(svc_data)
        )
        idx = ctx.setdefault("blob_index", {})
        entry = idx.get(key)
        if entry is not None:
            existing_req, existing_res, existing_svc, existing_id = entry
            try:
                same = (existing_req == req and existing_res == res and existing_svc == svc_data)
            except Exception:
                same = False
            if same:
                return existing_id
            # Hash collision: probe with a salted key.
            salt = 1
            while True:
                alt_key = (key, salt)
                entry = idx.get(alt_key)
                if entry is None:
                    key = alt_key
                    break
                if entry[0] == req and entry[1] == res and entry[2] == svc_data:
                    return entry[3]
                salt += 1
        blob_id = "b{0}".format(len(ctx["blobs"]))
        req_b64 = self.helpers.bytesToString(self.helpers.base64Encode(req)) if req else ""
        res_b64 = self.helpers.bytesToString(self.helpers.base64Encode(res)) if res else ""
        ctx["blobs"][blob_id] = {"req": req_b64, "res": res_b64, "svc": svc_data}
        idx[key] = (req, res, svc_data, blob_id)
        return blob_id

    def serialize_node(self, node, ctx=None):
        own_ctx = ctx is None
        if own_ctx:
            # Self-contained (used by copy/paste clipboard): embed blobs in
            # the returned node dict so deserialize_node can resolve them.
            ctx = {"blobs": {}, "blob_index": {}, "include_payloads": True}
        include_payloads = ctx.get("include_payloads", True)

        method_refs = {}
        linked_method = None
        linked_blob = None
        if include_payloads:
            for m, reqRes in node.method_requests.items():
                if reqRes:
                    method_refs[unicode(m)] = self._store_blob(ctx, reqRes)
            if node.linked_request:
                for m, reqRes in node.method_requests.items():
                    if reqRes is node.linked_request:
                        linked_method = unicode(m)
                        break
                if linked_method is None:
                    linked_blob = self._store_blob(ctx, node.linked_request)

        data = {
            "id": node.id,
            "text": node.text, "x": node.x, "y": node.y, "width": node.width, "height": node.height,
            "methods": [unicode(m) for m in node.methods],
            "statuses": [int(s) for s in node.statuses],
            "content_lengths": [int(c) for c in node.content_lengths],
            "severity": node.severity, "note": node.note, "privilege": getattr(node, 'privilege', ""),
            "custom_color": self.serialize_color(node.custom_color),
            "status": node.status,
            "tested_at": getattr(node, 'tested_at', ""),
            "params": [unicode(p) for p in node.params],
            "collapsed": getattr(node, 'collapsed', False),
            "is_manual": getattr(node, 'is_manual', False),
            "is_custom_mapping": getattr(node, 'is_custom_mapping', False),
            "manual_resize": getattr(node, 'manual_resize', False),
            "custom_cols": getattr(node, 'custom_cols', {}),
            "examples": list(getattr(node, 'examples', [])),
            "hit_count": int(getattr(node, 'hit_count', 0) or 0),
            "children": [self.serialize_node(child, ctx) for child in node.children]
        }
        if include_payloads:
            data["method_requests"] = method_refs
            data["linked_method"] = linked_method
            data["linked_blob"] = linked_blob
        if own_ctx:
            data["blobs"] = ctx["blobs"]
        return data

    def _decode_blob(self, blobs, decoded, blob_id):
        if blob_id in decoded:
            return decoded[blob_id]
        info = blobs.get(blob_id) if blobs else None
        if not info or not isinstance(info, dict):
            return None
        req_b64 = info.get("req", "")
        res_b64 = info.get("res", "")
        svc_data = info.get("svc", None)
        req_bytes = None
        res_bytes = None
        try:
            if req_b64: req_bytes = self.helpers.base64Decode(req_b64)
            if res_b64: res_bytes = self.helpers.base64Decode(res_b64)
        except Exception:
            req_bytes = None
            res_bytes = None
        svc = None
        if svc_data:
            try:
                svc = RestoredHttpService(svc_data["host"], svc_data["port"], svc_data["protocol"])
            except Exception:
                svc = None
        payload = (req_bytes, res_bytes, svc)
        decoded[blob_id] = payload
        return payload

    def deserialize_node(self, data, parent, blobs=None, decoded=None):
        if blobs is None:
            blobs = data.get("blobs", {}) if isinstance(data, dict) else {}
        if decoded is None:
            decoded = {}
        node = MindMapNode(data["text"], parent=parent)
        if "id" in data: node.id = data["id"]
        node.x = data.get("x", 0)
        node.y = data.get("y", 0)
        node.width = data.get("width", 70)
        node.height = data.get("height", 44)
        node.methods = set(data.get("methods", []))
        node.statuses = set(data.get("statuses", []))
        node.content_lengths = set(data.get("content_lengths", []))
        node.severity = data.get("severity", None)
        node.note = data.get("note", "")
        node.privilege = data.get("privilege", "")
        node.custom_color = self.deserialize_color(data.get("custom_color", None))

        node.status = data.get("status", "")
        node.tested_at = data.get("tested_at", u"")
        node.params = set(data.get("params", []))
        node.collapsed = data.get("collapsed", False)
        node.is_manual = data.get("is_manual", False)
        node.is_custom_mapping = data.get("is_custom_mapping", False)
        node.manual_resize = data.get("manual_resize", False)
        node.custom_cols = data.get("custom_cols", {})
        node.examples = list(data.get("examples", []))
        node.hit_count = int(data.get("hit_count", 0) or 0)

        node.method_requests = {}
        node.linked_request = None
        method_raw = data.get("method_requests", {}) or {}
        if isinstance(method_raw, dict):
            for m, m_data in method_raw.items():
                m_name = unicode(m)
                if isinstance(m_data, dict):
                    # Legacy inline format {"req": b64, "res": b64, "svc": {...}}
                    m_req_b64 = m_data.get("req", "")
                    m_res_b64 = m_data.get("res", "")
                    m_svc_data = m_data.get("svc", None)
                    req_bytes = self.helpers.base64Decode(m_req_b64) if m_req_b64 else None
                    res_bytes = self.helpers.base64Decode(m_res_b64) if m_res_b64 else None
                    svc = None
                    if m_svc_data:
                        svc = RestoredHttpService(m_svc_data["host"], m_svc_data["port"], m_svc_data["protocol"])
                    node.method_requests[m_name] = RestoredReqRes(req_bytes, res_bytes, svc)
                elif isinstance(m_data, basestring):
                    payload = self._decode_blob(blobs, decoded, m_data)
                    if payload is not None:
                        node.method_requests[m_name] = RestoredReqRes(payload[0], payload[1], payload[2])

        linked_method = data.get("linked_method")
        linked_blob = data.get("linked_blob")
        if linked_method is not None and unicode(linked_method) in node.method_requests:
            node.linked_request = node.method_requests[unicode(linked_method)]
        elif linked_blob:
            payload = self._decode_blob(blobs, decoded, linked_blob)
            if payload is not None:
                node.linked_request = RestoredReqRes(payload[0], payload[1], payload[2])
        else:
            # Legacy inline linked request (old exports/workspaces).
            req_b64 = data.get("req_b64", "")
            res_b64 = data.get("res_b64", "")
            svc_data = data.get("svc_data", None)
            if req_b64 or res_b64:
                req_bytes = self.helpers.base64Decode(req_b64) if req_b64 else None
                res_bytes = self.helpers.base64Decode(res_b64) if res_b64 else None
                svc = None
                if svc_data:
                    svc = RestoredHttpService(svc_data["host"], svc_data["port"], svc_data["protocol"])
                node.linked_request = RestoredReqRes(req_bytes, res_bytes, svc)

        if node.method_requests or node.linked_request:
            self.register_node_payloads(node)
        else:
            # Metadata-only undo snapshot: re-attach the live payloads that
            # belong to this node id (kept in the payload store).
            self._ensure_payload_store()
            entry = self._node_payloads.get(node.id)
            if entry:
                node.method_requests = entry["method_requests"]
                node.linked_request = entry["linked"]

        for child_data in data.get("children", []):
            node.children.append(self.deserialize_node(child_data, node, blobs, decoded))
        return node