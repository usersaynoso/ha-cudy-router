"""Constants for the Cudy Router integration."""

DOMAIN = "cudy_router"

EVENT_SMS_RECEIVED = "cudy_router_sms_received"

DEFAULT_SCAN_INTERVAL = 60
MIN_SCAN_INTERVAL = 15
MAX_SCAN_INTERVAL = 3600

MODULE_MODEM = "modem"
MODULE_DEVICES = "devices"
MODULE_SYSTEM = "system"
MODULE_DATA_USAGE = "data_usage"
MODULE_SMS = "sms"
MODULE_WIFI_2G = "wifi_2g"
MODULE_WIFI_5G = "wifi_5g"
MODULE_LAN = "lan"
MODULE_MESH = "mesh"
MODULE_VPN = "vpn"
MODULE_WAN = "wan"
MODULE_WAN_INTERFACES = "wan_interfaces"
MODULE_WISP = "wisp"
MODULE_DHCP = "dhcp"
MODULE_LOAD_BALANCING = "load_balancing"
MODULE_CELLULAR_SETTINGS = "cellular_settings"
MODULE_WIRELESS_SETTINGS = "wireless_settings"
MODULE_VPN_SETTINGS = "vpn_settings"
MODULE_AUTO_UPDATE_SETTINGS = "auto_update_settings"
MODULE_FIRMWARE_UPDATE = "firmware_update"

SECTION_DETAILED = "detailed"
SECTION_DEVICE_LIST = "device_list"
SECTION_MESH_DEVICES = "mesh_devices"

OPTIONS_DEVICELIST = "device_list"
OPTIONS_AUTO_ADD_CONNECTED_DEVICES = "auto_add_connected_devices"
OPTIONS_AUTO_ADD_DEVICE_TRACKERS = "auto_add_device_trackers"
OPTIONS_TRACKED_DEVICE_MACS = "tracked_device_macs"
OPTIONS_SHOW_SMS_PANEL_IN_SIDEBAR = "show_sms_panel_in_sidebar"
OPTIONS_TRACK_GUEST_NETWORK = "track_guest_network"
# Connection security, requested in issue #53. Both default off, matching earlier releases.
OPTIONS_STRICT_HTTPS = "strict_https"
OPTIONS_CERTIFICATE_FINGERPRINT = "certificate_fingerprint"

# Mesh device attributes
ATTR_MESH_MAC = "mac_address"
ATTR_MESH_MODEL = "model"
ATTR_MESH_FIRMWARE = "firmware_version"
ATTR_MESH_NAME = "name"
ATTR_MESH_STATUS = "status"
ATTR_MESH_IP = "ip_address"


def normalize_scan_interval(value: object) -> int:
    """Normalize scan interval to a safe range."""
    try:
        interval = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_SCAN_INTERVAL

    return max(MIN_SCAN_INTERVAL, min(MAX_SCAN_INTERVAL, interval))
