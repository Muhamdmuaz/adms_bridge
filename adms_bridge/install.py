import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

CUSTOM_FIELDS = {
	"Employee Checkin": [
		{
			"fieldname": "adms_raw_time",
			"label": "Original Punch Time (ADMS)",
			"fieldtype": "Datetime",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "time",
			"description": "The punch exactly as the machine recorded it. 'Time' may be rounded by ADMS Bridge Settings.",
		}
	]
}


def ensure_custom_fields():
	"""Runs after install and after every migrate, so a deploy never leaves the field missing."""
	if frappe.db.exists("DocType", "Employee Checkin"):
		create_custom_fields(CUSTOM_FIELDS, ignore_validate=True, update=True)
	# Role for the API user another site's Webhook logs in with (adms_bridge.adms.commands.remote_employee).
	if not frappe.db.exists("Role", "ADMS Bridge Remote"):
		frappe.get_doc({"doctype": "Role", "role_name": "ADMS Bridge Remote", "desk_access": 0}).insert(ignore_permissions=True)
