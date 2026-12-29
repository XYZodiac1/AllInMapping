# -*- coding: utf-8 -*-
"""Visibility rules shared by the map and grid (filters, hide-tested, statuses)."""


class FilteringMixin(object):
    """Visibility rules shared by the map and grid (filters, hide-tested, statuses)."""

    def get_hidden_statuses(self):
        if hasattr(self, 'hide_status_field'):
            raw_st = self.hide_status_field.getText().strip()
            if raw_st:
                try:
                    return set([int(x.strip()) for x in raw_st.split(",") if x.strip().isdigit()])
                except:
                    pass
            else:
                return set()
        # Keep 500 and 301/302 visible by default - they are strong pentest
        # signals (server errors, auth/redirect flows).
        return {0, 404}

    def clear_should_show_cache(self):
        """Invalidate cached visibility decisions and parsed filter settings.

        Called at the start of every rebuild (populate_grid / auto_arrange) -
        without this, should_show() used to re-read and re-parse every filter
        text field for every node, and re-walk descendants repeatedly, which
        became O(N * depth) on large maps.
        """
        self._should_show_cache = {}
        self._cached_filter_settings = None

    def _get_filter_settings(self):
        if getattr(self, '_cached_filter_settings', None) is not None:
            return self._cached_filter_settings

        has_param_filter = hasattr(self, 'param_only_cb') and self.param_only_cb.isSelected()
        has_hide_get_filter = hasattr(self, 'hide_get_cb') and self.hide_get_cb.isSelected()

        hide_cls = set()
        if hasattr(self, 'cl_filter_field'):
            raw_cl = self.cl_filter_field.getText().strip()
            if raw_cl:
                try: hide_cls = set([int(x.strip()) for x in raw_cl.split(",") if x.strip().isdigit()])
                except: pass

        hide_statuses = self.get_hidden_statuses()

        ext_excludes = []
        ext_includes = []
        if hasattr(self, 'filterField'):
            raw_ex = self.filterField.getText().strip().lower()
            ext_excludes = [x.strip() for x in raw_ex.split(',') if x.strip()]

            raw_inc = self.includeField.getText().strip().lower()
            ext_includes = [x.strip() for x in raw_inc.split(',') if x.strip()]

        settings = {
            "hide_tested": getattr(self, 'hide_tested', False),
            "has_param_filter": has_param_filter,
            "has_hide_get_filter": has_hide_get_filter,
            "hide_cls": hide_cls,
            "hide_statuses": hide_statuses,
            "ext_excludes": ext_excludes,
            "ext_includes": ext_includes,
        }
        self._cached_filter_settings = settings
        return settings

    def _compute_should_show(self, node, settings, cache):
        if settings["hide_tested"] and node.status == "Tested":
            cache[node] = False
            return False

        if node == self.activeRoot:
            cache[node] = True
            return True

        if getattr(node, 'is_manual', False) or getattr(node, 'is_playbook_node', False) or node.note or node.custom_color or node.status:
            cache[node] = True
            return True

        has_http_data = bool(node.methods or node.statuses or node.params)

        passes_filters = True
        if has_http_data:
            if settings["has_param_filter"] and not node.params: passes_filters = False
            if settings["has_hide_get_filter"] and (not node.methods or all(m == "GET" for m in node.methods)): passes_filters = False
            if settings["hide_cls"] and node.content_lengths and all(cl in settings["hide_cls"] for cl in node.content_lengths): passes_filters = False
            if settings["hide_statuses"] and node.statuses and all(s in settings["hide_statuses"] for s in node.statuses): passes_filters = False

            txt = node.text.lower()
            if settings["ext_excludes"] and any(txt.endswith(ext) for ext in settings["ext_excludes"]): passes_filters = False
            if settings["ext_includes"] and "." in txt and not any(txt.endswith(ext) for ext in settings["ext_includes"]): passes_filters = False
        else:
            passes_filters = False

        if passes_filters:
            cache[node] = True
            return True

        for child in node.children:
            if child in cache:
                if cache[child]:
                    cache[node] = True
                    return True
            elif self._compute_should_show(child, settings, cache):
                cache[node] = True
                return True
        cache[node] = False
        return False

    def should_show(self, node):
        cache = getattr(self, '_should_show_cache', None)
        if cache is None:
            self._should_show_cache = {}
            cache = self._should_show_cache
        elif node in cache:
            return cache[node]

        settings = self._get_filter_settings()
        return self._compute_should_show(node, settings, cache)
