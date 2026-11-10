import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

MAX_MINUTES = 180


class ADMSBridgeSettings(Document):
	def validate(self):
		for row in self.get("round_rules") or []:
			before, after = cint(row.minutes_before), cint(row.minutes_after)
			if not 0 <= before <= MAX_MINUTES or not 0 <= after <= MAX_MINUTES:
				frappe.throw(_("Row {0}: minutes must be between 0 and {1}.").format(row.idx, MAX_MINUTES))
			if cint(row.enabled) and not row.shift_type:
				frappe.throw(_("Row {0}: choose the Shift Type this rule is for.").format(row.idx))
			if cint(row.enabled) and not (before or after):
				frappe.throw(_("Row {0}: set Minutes Before and/or Minutes After, or untick Enabled.").format(row.idx))

	def on_update(self):
		# Saving the settings (e.g. after fixing a key) sends punches that failed or matched nobody, once.
		if any((r.get("forward_to_site") or "").strip() for r in self.get("devices") or []):
			from adms_bridge.adms import forward

			forward.kick(include_failed=True)
