app_name = "adms_bridge"
app_title = "ADMS Bridge"
app_publisher = "ADMS Bridge contributors"
app_description = "Receive ZKTeco ADMS push attendance directly inside a Frappe/ERPNext site"
app_email = ""
app_license = "mit"

required_apps = ["hrms"]

after_install = "adms_bridge.install.ensure_custom_fields"
after_migrate = "adms_bridge.install.ensure_custom_fields"

# Runs before routing, so /iclock/* can be answered at the site root,
# which is the fixed path ZKTeco ADMS firmware calls.
before_request = ["adms_bridge.adms.handler.before_request"]

scheduler_events = {
	"daily": [
		"adms_bridge.adms.handler.clear_old_logs",
		"adms_bridge.adms.forward.clear_old_queue",
		"adms_bridge.adms.forward.retry_waiting",
		"adms_bridge.adms.commands.clear_old",
		"adms_bridge.vendor_rates.scheduled_sync",
	],
}

# Desktop icons that point inside the site open in the same tab.
app_include_js = ["/assets/adms_bridge/js/desk_icon_same_tab.js", "/assets/adms_bridge/js/urdu_desk.js"]

jinja = {
	"methods": ["adms_bridge.veneer_scan.qr_svg"],
}

doc_events = {
	"Employee": {
		"on_update": "adms_bridge.adms.commands.employee_changed",
		"on_trash": "adms_bridge.adms.commands.employee_deleted",
	},
}
