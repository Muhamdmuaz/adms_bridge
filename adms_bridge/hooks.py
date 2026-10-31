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
	"all": ["adms_bridge.adms.forward.process_queue"],
	"daily": ["adms_bridge.adms.handler.clear_old_logs", "adms_bridge.adms.forward.clear_old_queue"],
}
