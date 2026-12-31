import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

# how hard a job's design is, and its picture: staff information for rating new work, never printed for the customer
DESIGN_FIELDS = [
	{"fieldname": "custom_design_level", "label": "Design Level", "fieldtype": "Select", "options": "\nAsaan\nDarmiyana\nMushkil",
		"insert_after": "description", "allow_on_submit": 1, "print_hide": 1},
	{"fieldname": "custom_design_image", "label": "Design Picture", "fieldtype": "Attach Image",
		"insert_after": "custom_design_level", "allow_on_submit": 1, "print_hide": 1},
]

CUSTOM_FIELDS = {
	"Sales Order Item": DESIGN_FIELDS,
	# the bill line's own copy is only for bills without a Sales Order: never copied from the order, which stays the one source
	"Sales Invoice Item": [dict(f, no_copy=1) for f in DESIGN_FIELDS],
	"Project": [
		{"fieldname": "custom_received", "label": "Customer Material (Veneer Scan)", "fieldtype": "Long Text", "insert_after": "customer",
			"hidden": 1, "read_only": 1, "no_copy": 1, "print_hide": 1},
	],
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
	fields = {dt: f for dt, f in CUSTOM_FIELDS.items() if frappe.db.exists("DocType", dt)}
	if fields:
		create_custom_fields(fields, ignore_validate=True, update=True)
	# Role for the API user another site's Webhook logs in with (adms_bridge.adms.commands.remote_employee).
	if not frappe.db.exists("Role", "ADMS Bridge Remote"):
		frappe.get_doc({"doctype": "Role", "role_name": "ADMS Bridge Remote", "desk_access": 0}).insert(ignore_permissions=True)
