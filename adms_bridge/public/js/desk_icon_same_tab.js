// Desktop icons whose link is a page inside this site (e.g. "/app/veneer-scan")
// are rendered by Frappe as full URLs with target=_blank, so they open in a new tab.
// Open such icons in the same tab instead. Ctrl/Cmd/Shift/middle-click still open a new tab.
(function () {
	document.addEventListener(
		"click",
		function (e) {
			if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
			const a = e.target && e.target.closest && e.target.closest("a.desktop-icon[target='_blank']");
			if (!a || !a.href || a.hostname !== window.location.hostname) return;
			if (a.classList.contains("desktop-edit-mode") && !a.getAttribute("href")) return;
			const parts = (a.pathname || "").split("/").filter(Boolean);
			if (!parts.length || !["app", "desk"].includes(parts[0]) || parts.length < 2) return;
			if (!window.frappe || !frappe.set_route) return;
			e.preventDefault();
			e.stopPropagation();
			if (a.search) {
				frappe.route_options = Object.fromEntries(new URLSearchParams(a.search));
			}
			try {
				frappe.desktop_utils && frappe.desktop_utils.close_desktop_modal && frappe.desktop_utils.close_desktop_modal();
			} catch (err) {
				/* ignore */
			}
			frappe.set_route(...parts.slice(1).map(decodeURIComponent));
		},
		true
	);
})();
