# -*- coding: utf-8 -*-
"""Turning Burp traffic (live proxy, site map/history, "Send to map") into map nodes."""
from javax.swing import JLabel, JMenuItem, JOptionPane, SwingUtilities
from java.awt import Color
import re
import uuid
from java.util import ArrayList

from allinmapping.constants import (
    MAX_STORED_REQUEST_BYTES, MAX_STORED_RESPONSE_BYTES,
    WILDCARD_404_KEEP_PER_HOST, MAX_404_NODES_PER_HOST, current_timestamp
)
from allinmapping.model import MindMapNode, RestoredReqRes


_NUMERIC_SEGMENT_RE = re.compile(r"^\d+$")
_UUID_SEGMENT_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX_SEGMENT_RE = re.compile(r"^[0-9a-fA-F]{16,}$")

# Batch size for Load Scope & History: keeps Burp's UI responsive between
# chunks instead of freezing the EDT for the entire history.
SCOPE_LOAD_CHUNK_SIZE = 200


class IngestMixin(object):
    """Turning Burp traffic (live proxy, site map/history, "Send to map") into map nodes."""

    def is_id_segment(self, part):
        """True for path segments that represent resource IDs/tokens."""
        if not part:
            return False
        if _NUMERIC_SEGMENT_RE.match(part):
            return True
        if _UUID_SEGMENT_RE.match(part):
            return True
        if _HEX_SEGMENT_RE.match(part):
            return True
        return False

    def _get_noisy_404_state(self, host):
        store = getattr(self, '_noisy_404_hosts', None)
        if store is None:
            store = {}
            self._noisy_404_hosts = store
        hs = store.get(host)
        if hs is None:
            hs = {"sig_paths": {}, "new_nodes": 0, "skipped": 0}
            store[host] = hs
        return hs

    def _response_signature(self, response, resp_info):
        """Cheap body signature (length + hash of first 4 KB) for 404 grouping."""
        try:
            offset = resp_info.getBodyOffset()
        except Exception:
            offset = 0
        if offset is None or offset < 0 or offset > len(response):
            offset = 0
        body_len = len(response) - offset
        if body_len <= 0:
            return (0, 0)
        sample = response[offset:offset + 4096]
        return (body_len, self._payload_hash_value(sample))

    def _path_exists(self, root, labels):
        node = root
        for lbl in labels:
            nxt = node.find_child(lbl)
            if nxt is None:
                return False
            node = nxt
        return True

    def get_content_length(self, response, resp_info=None):
        if not response: return 0
        info = resp_info if resp_info is not None else self.helpers.analyzeResponse(response)
        for header in info.getHeaders():
            if header.lower().startswith("content-length:"):
                try: return int(header.split(":")[1].strip())
                except: pass
        return len(response) - info.getBodyOffset()

    def extract_custom_mapping_value(self, rule, raw_text):
        start = rule.get("start", "")
        end = rule.get("end", "")
        if not start or not end: return None

        # Collect every place "start" occurs, since it can legitimately repeat
        # (nested objects, repeated field names, nearby headers) and a naive
        # "first occurrence" search would then anchor on the wrong one
        # depending on what else happens to be in that particular request.
        candidates = []
        search_from = 0
        while True:
            start_idx = raw_text.find(start, search_from)
            if start_idx == -1: break
            value_start = start_idx + len(start)
            end_idx = raw_text.find(end, value_start)
            if end_idx != -1:
                candidates.append((start_idx, raw_text[value_start:end_idx]))
            search_from = start_idx + 1

        if not candidates: return None

        ratio = rule.get("sample_offset_ratio")
        if ratio is not None and len(candidates) > 1:
            target_pos = ratio * len(raw_text)
            _, raw_value = min(candidates, key=lambda c: abs(c[0] - target_pos))
        else:
            _, raw_value = candidates[0]

        value = raw_value.strip()
        value = u" ".join(value.split())
        if not value: return None
        if len(value) > 80: value = value[:77] + u"..."
        return value

    def createMenuItems(self, invocation):
        menu_list = ArrayList()
        context = invocation.getInvocationContext()
        if context in [invocation.CONTEXT_PROXY_HISTORY, invocation.CONTEXT_MESSAGE_EDITOR_REQUEST, invocation.CONTEXT_MESSAGE_VIEWER_REQUEST]:
            item = JMenuItem("Send to MindMap Playbook")
            messages = invocation.getSelectedMessages()
            if messages:
                item.addActionListener(lambda e: self.handle_global_send_to_map(messages[0]))
                menu_list.add(item)
        return menu_list

    def handle_global_send_to_map(self, reqRes):
        if getattr(self, 'is_prompting', False): return 
        self.is_prompting = True

        try:
            info = self.helpers.analyzeRequest(reqRes)
            url_obj = info.getUrl()
            host = url_obj.getHost()

            if host not in self.target_roots:
                self.add_target_tab(host)

            target_root = self.target_roots[host]

            node_title = JOptionPane.showInputDialog(self.mainPanel, "Enter a title for this Attack Box:", "Test for XYZ attack")
            if not node_title or not node_title.strip():
                return

            self.save_state()

            new_node = MindMapNode(node_title.strip(), parent=target_root)
            new_node.is_playbook_node = True

            method = info.getMethod()
            new_node.methods.add(method)
            saved = self.callbacks.saveBuffersToTempFiles(reqRes)
            req_b = saved.getRequest() or reqRes.getRequest()
            res_b = saved.getResponse() or reqRes.getResponse()
            if req_b and len(req_b) > MAX_STORED_REQUEST_BYTES:
                req_b = req_b[:MAX_STORED_REQUEST_BYTES]
            if res_b and len(res_b) > MAX_STORED_RESPONSE_BYTES:
                res_b = res_b[:MAX_STORED_RESPONSE_BYTES]
            res_b = self._intern_response_bytes(res_b)
            svc = saved.getHttpService() or reqRes.getHttpService()
            rr = RestoredReqRes(req_b, res_b, svc)
            new_node.method_requests[method] = rr
            new_node.linked_request = rr
            self.register_node_payloads(new_node)

            dummy_label = JLabel()
            fm = dummy_label.getFontMetrics(dummy_label.getFont())
            new_node.width = max(90, fm.stringWidth(new_node.text) + 24)
            new_node.custom_color = Color(0, 127, 255, 51)

            target_root.children.append(new_node)
            self.selected_nodes = {new_node}

            if self.activeRoot != target_root:
                for i in range(self.tabbed_pane.getTabCount()):
                    panel = self.tabbed_pane.getComponentAt(i)
                    if panel.getClientProperty("target_root") == target_root:
                        self.tabbed_pane.setSelectedIndex(i)
                        break

            self.auto_arrange(None)
        finally:
            SwingUtilities.invokeLater(lambda: setattr(self, 'is_prompting', False))

    def serialize_req_res(self, reqRes):
        req_b64 = ""
        res_b64 = ""
        svc_data = None
        req = reqRes.getRequest()
        if req: req_b64 = self.helpers.bytesToString(self.helpers.base64Encode(req))
        res = reqRes.getResponse()
        if res: res_b64 = self.helpers.bytesToString(self.helpers.base64Encode(res))
        svc = reqRes.getHttpService()
        if svc:
            svc_data = {
                "host": svc.getHost(),
                "port": svc.getPort(),
                "protocol": svc.getProtocol()
            }
        return req_b64, res_b64, svc_data

    def processHttpMessage(self, toolFlag, messageIsRequest, messageInfo):
        if messageIsRequest: return

        if self.is_recording_feature and toolFlag == self.callbacks.TOOL_PROXY:
            info = self.helpers.analyzeRequest(messageInfo)
            if info and info.getUrl() and self.callbacks.isInScope(info.getUrl()):
                req_b64, res_b64, svc_data = self.serialize_req_res(messageInfo)
                self.recorded_reqs.append({
                    "id": str(uuid.uuid4()),
                    "method": info.getMethod(),
                    "url": unicode(info.getUrl()),
                    "notes": "",
                    "privilege": "",
                    "req_b64": req_b64,
                    "res_b64": res_b64,
                    "svc_data": svc_data
                })
                self._dirty_since_save = True
                if hasattr(self, 'features_reqs_model') and self.features_reqs_model.current_feature is None:
                    SwingUtilities.invokeLater(lambda: self.update_features_detail_table())

        if toolFlag not in [self.callbacks.TOOL_PROXY, self.callbacks.TOOL_REPEATER]: return
        if not hasattr(self, 'live_sync_cb') or not self.live_sync_cb.isSelected(): return

        # Snapshot right here, synchronously, on Burp's own calling thread -
        # not inside the deferred lambda below. messageInfo can be a live,
        # mutable object (e.g. a reused Proxy connection buffer or a
        # Repeater tab); if several messages arrive in a burst (a page load
        # pulling in many static assets at once) the invokeLater queue can
        # back up, and by the time a queued call actually runs, Burp may
        # have already repurposed this same object for a later message -
        # pairing this node with someone else's response. Snapshotting now,
        # while messageInfo is still guaranteed to be this exact message,
        # avoids that race entirely.
        saved_req_res = self.callbacks.saveBuffersToTempFiles(messageInfo)
        # Already snapshotted above - process_live_request must not snapshot
        # the same message a second time (duplicate temp-file IO per response).
        SwingUtilities.invokeLater(lambda: self.process_live_request(saved_req_res, toolFlag, already_saved=True))

    def process_live_request(self, reqRes, toolFlag, bypass_live_sync_check=False, pre_info=None, already_saved=False):
        # Snapshot reqRes to temp files immediately, before touching it any
        # other way, and do all further analysis from this frozen copy.
        # reqRes itself can be a live, mutable Burp object - a Repeater tab
        # is reused/updated in place across resends, and a proxy history
        # entry can be mutated afterwards (e.g. by a session-handling rule
        # that auto-retries on a redirect/invalid-session response). Reading
        # it again later in this function (as this code used to, for the
        # custom-mapping text and for the saved artifact) could pick up a
        # different response than the one actually classified below, so the
        # node's status badge and its stored/displayed request-response
        # pair could end up mismatched.
        if already_saved:
            saved_req_res = reqRes
        else:
            saved_req_res = self.callbacks.saveBuffersToTempFiles(reqRes)
        request_bytes = saved_req_res.getRequest()

        info = pre_info if pre_info is not None else self.helpers.analyzeRequest(saved_req_res)
        if not info or not info.getUrl(): return

        # saveBuffersToTempFiles() can occasionally hand back a persisted
        # snapshot whose response hasn't actually finished being written to
        # its backing temp file yet - getResponse() then comes back empty
        # even though reqRes (the object just snapshotted from) already has
        # it. This shows up mostly under load_scope_and_history(), which
        # snapshots a whole batch of history entries back to back. Fall
        # back to reading straight off the original object before giving up.
        response = saved_req_res.getResponse() or reqRes.getResponse()
        if not response or len(response) == 0: return
        if not request_bytes:
            request_bytes = reqRes.getRequest()

        resp_info = self.helpers.analyzeResponse(response)
        status_code = resp_info.getStatusCode()

        # Hidden statuses are display-only: requests are still mapped (with
        # metadata), but their response bodies are not retained.
        is_hidden_status = status_code in self.get_hidden_statuses()

        url_obj = info.getUrl()
        url_str_full = unicode(url_obj)

        matched_target = url_obj.getHost()

        if matched_target not in self.target_roots:
            if self.callbacks.isInScope(url_obj):
                self.add_target_tab(matched_target)
            else:
                return

        if not bypass_live_sync_check:
            if url_str_full in self.live_processed_urls and toolFlag != self.callbacks.TOOL_REPEATER: return
            if len(self.live_processed_urls) > 50000:
                # Bound the seen-URL set on very long sessions; clearing only
                # means recently seen URLs are processed once more.
                self.live_processed_urls.clear()
            self.live_processed_urls.add(url_str_full)

        targetRoot = self.target_roots[matched_target]
        cl = self.get_content_length(response, resp_info)
        method = info.getMethod()

        params = set()
        for p in info.getParameters():
            if p.getType() == 0: 
                params.add(p.getName())

        path = url_obj.getPath()
        current_node = targetRoot
        is_new_data = False

        # Collapse numeric/UUID/hex ID segments into {id} template nodes so
        # /themes/1, /themes/2 ... share one node (keeps huge maps usable).
        collapse_ids = getattr(self, 'collapse_ids', True)
        labels = []
        if path and path != "/":
            for part in path.split("/"):
                if not part: continue
                labels.append(u"{id}" if (collapse_ids and self.is_id_segment(part)) else part)

        # Wildcard/soft-404 noise control: fuzzers can generate thousands of
        # distinct paths that all return the same 404 body. Keep the first N
        # distinct paths per host+signature (and a per-host cap) instead of
        # flooding the map. Existing nodes are always updated.
        if status_code == 404 and labels and toolFlag != self.callbacks.TOOL_REPEATER:
            if not self._path_exists(targetRoot, labels):
                sig = self._response_signature(response, resp_info)
                hs = self._get_noisy_404_state(matched_target)
                kept = hs["sig_paths"].get(sig)
                if kept is None:
                    kept = set()
                    hs["sig_paths"][sig] = kept
                if len(kept) >= WILDCARD_404_KEEP_PER_HOST or hs["new_nodes"] >= MAX_404_NODES_PER_HOST:
                    hs["skipped"] += 1
                    self._noisy_404_skipped_total = getattr(self, '_noisy_404_skipped_total', 0) + 1
                    return
                kept.add(path)
                hs["new_nodes"] += 1

        for part_label in labels:
            next_node = current_node.find_child(part_label)
            if next_node is None:
                # Prevent forged paths in Repeater from creating new junk nodes
                if toolFlag == self.callbacks.TOOL_REPEATER:
                    return

                next_node = MindMapNode(part_label, parent=current_node)
                current_node.children.append(next_node)
                is_new_data = True
            current_node = next_node

        applicable_rules = [r for r in self.custom_mappings if r.get("host") in (matched_target.lower(), "*")]
        if applicable_rules:
            raw_text = None
            try:
                raw_text = self.helpers.bytesToString(request_bytes)
            except Exception:
                raw_text = None

            if raw_text:
                for rule in applicable_rules:
                    value = self.extract_custom_mapping_value(rule, raw_text)
                    if not value: continue
                    label = u"[{0}] {1}".format(rule.get("name") or "Match", value)
                    next_node = current_node.find_child(label)
                    if next_node is None:
                        next_node = MindMapNode(label, parent=current_node)
                        next_node.is_custom_mapping = True
                        current_node.children.append(next_node)
                        is_new_data = True
                    current_node = next_node

        before_m = len(current_node.methods)
        current_node.methods.add(method)
        if len(current_node.methods) > before_m: is_new_data = True

        if status_code:
            before_s = len(current_node.statuses)
            current_node.statuses.add(status_code)
            if len(current_node.statuses) > before_s: is_new_data = True

        if cl is not None:
            before_cl = len(current_node.content_lengths)
            current_node.content_lengths.add(cl)
            if len(current_node.content_lengths) > before_cl: is_new_data = True

        before_p = len(current_node.params)
        current_node.params.update(params)
        if len(current_node.params) > before_p: is_new_data = True

        try:
            current_node.add_example(url_str_full)
        except Exception:
            pass

        # Store a plain, immutable wrapper around the bytes already
        # validated above rather than saved_req_res itself - this node may
        # not get clicked (and its getRequest()/getResponse() actually
        # called) until long after this function returns, and it should
        # never be possible for that later read to come back different
        # from what was just validated here. Payload sizes are bounded and
        # identical responses are interned to protect Burp's heap.
        if request_bytes and len(request_bytes) > MAX_STORED_REQUEST_BYTES:
            stored_request = request_bytes[:MAX_STORED_REQUEST_BYTES]
        else:
            stored_request = request_bytes
        if is_hidden_status:
            # Keep the request for replay/probing, but don't spend the
            # response payload budget on hidden-status bodies (404s etc).
            stored_response = None
        else:
            if response and len(response) > MAX_STORED_RESPONSE_BYTES:
                stored_response = response[:MAX_STORED_RESPONSE_BYTES]
            else:
                stored_response = response
            stored_response = self._intern_response_bytes(stored_response)
        stable_req_res = RestoredReqRes(
            stored_request, stored_response,
            saved_req_res.getHttpService() or reqRes.getHttpService()
        )
        current_node.method_requests[method] = stable_req_res
        existing_linked = current_node.linked_request
        if (not is_hidden_status) or existing_linked is None or existing_linked.getResponse() is None:
            current_node.linked_request = stable_req_res
        self.register_node_payloads(current_node)
        self._dirty_since_save = True

        if toolFlag == self.callbacks.TOOL_REPEATER:
            if current_node.status != "Tested":
                current_node.status = "Tested"
                current_node.tested_at = current_timestamp()
                is_new_data = True

        if is_new_data and targetRoot == self.activeRoot:
            self.schedule_auto_arrange()

    def cancel_scope_load(self):
        self._scope_token = getattr(self, '_scope_token', 0) + 1
        self._loading_scope = False
        self._batch_loading = False
        self._scope_queue = []
        self._scope_index = 0

    def load_scope_and_history(self):
        self._scope_token = getattr(self, '_scope_token', 0) + 1
        token = self._scope_token
        self._scope_queue = list(self.callbacks.getProxyHistory()) + list(self.callbacks.getSiteMap(None))
        self._scope_index = 0
        self._scope_total = len(self._scope_queue)
        self._loading_scope = True
        self._batch_loading = True
        self._scope_404_skipped_start = getattr(self, '_noisy_404_skipped_total', 0)
        self.callbacks.printOutput(u"AllInMapping: loading scope/history ({0} items)...".format(self._scope_total))
        self._process_scope_chunk(token)

    def _process_scope_chunk(self, token=None):
        if token is not None and token != getattr(self, '_scope_token', None):
            return
        try:
            queue = self._scope_queue
            end_index = min(self._scope_index + SCOPE_LOAD_CHUNK_SIZE, len(queue))
            tool_proxy = self.callbacks.TOOL_PROXY
            while self._scope_index < end_index:
                reqRes = queue[self._scope_index]
                self._scope_index += 1
                try:
                    if not reqRes.getResponse(): continue
                    info = self.helpers.analyzeRequest(reqRes)
                    if not info: continue
                    url_obj = info.getUrl()
                    if self.callbacks.isInScope(url_obj):
                        self.process_live_request(reqRes, tool_proxy, bypass_live_sync_check=True, pre_info=info)
                except Exception as e:
                    # One malformed/unusual entry must not silently abort every
                    # remaining request in the batch.
                    try:
                        bad_url = unicode(self.helpers.analyzeRequest(reqRes).getUrl())
                    except Exception:
                        bad_url = "<unknown URL>"
                    self.callbacks.printError(u"load_scope_and_history: failed on {0}: {1}".format(bad_url, e))
            if self._scope_index < len(queue):
                if hasattr(self, 'last_saved_label'):
                    try:
                        self.last_saved_label.setText(
                            u"Loading scope: {0}/{1}".format(self._scope_index, self._scope_total))
                    except Exception:
                        pass
                # Yield back to the EDT so Burp stays responsive between chunks.
                SwingUtilities.invokeLater(lambda: self._process_scope_chunk(token))
                return
        except Exception as e:
            self.callbacks.printError("load_scope_and_history chunk failed: " + str(e))
            self._scope_index = len(getattr(self, '_scope_queue', []))
        finally:
            if token is None or token == getattr(self, '_scope_token', None):
                if not (getattr(self, '_scope_index', 0) < len(getattr(self, '_scope_queue', []))):
                    self._finish_scope_load()

    def _finish_scope_load(self):
        self._loading_scope = False
        self._batch_loading = False
        self._scope_queue = []
        # One layout/table rebuild for the whole batch instead of one per URL.
        if hasattr(self, 'cancel_scheduled_arrange'):
            self.cancel_scheduled_arrange()
        if self.activeRoot:
            self.auto_arrange(None)
            if hasattr(self, 'update_toolbar'):
                self.update_toolbar()
        if hasattr(self, 'update_last_saved_label'):
            self.update_last_saved_label()
        self.callbacks.printOutput(u"AllInMapping: scope/history loaded ({0} items).".format(self._scope_total))
        skipped = getattr(self, '_noisy_404_skipped_total', 0) - getattr(self, '_scope_404_skipped_start', 0)
        if skipped > 0:
            self.callbacks.printOutput(
                u"AllInMapping: suppressed {0} repetitive wildcard/soft-404 path(s) "
                u"(kept capped samples; see Hide Statuses filter to view 404s).".format(skipped))

    def rebuild_map_from_history(self):
        self.target_roots = {}
        self.tabbed_pane.removeAll()
        self.activeRoot = None
        self.live_processed_urls = set()
        self._noisy_404_hosts = {}
        self._noisy_404_skipped_total = 0
        if hasattr(self, '_reset_payload_store'):
            self._reset_payload_store()
        self.load_scope_and_history()
