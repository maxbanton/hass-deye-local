"""Constants for Deye Local."""

from __future__ import annotations

DOMAIN = "deye_local"
MANUFACTURER = "Deye"

# GATT layout of loggers that advertise service 0922. Commands are ASCII lines written to the
# command characteristic (write with response); replies arrive as notifications.
SERVICE_UUID = "00000922-0000-1000-8000-00805f9b34fb"
COMMAND_CHAR = "0000fec7-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR = "0000fed8-0000-1000-8000-00805f9b34fb"

CONF_DEVICE_TYPE = "device_type"
CONF_SERIAL = "serial"
# Readings this unit reports differently from Deye's protocol, kept so a restart
# shows them right before the readings can tell again.
CONF_VARIANTS = "variants"
# Where versions up to 0.7.1 keep them. They fail on a name they do not know, so
# new names never go there.
CONF_COARSE = "coarse"

# The logger answers reads from a cache the inverter refreshes every few seconds,
# so polling faster than the minimum only adds Bluetooth traffic and database
# writes. The default leaves room for a reconnect on every poll.
CONF_SCAN_INTERVAL = "scan_interval"
DEFAULT_SCAN_INTERVAL = 30  # seconds
DEFAULT_TCP_SCAN_INTERVAL = 10  # connecting takes no time over TCP
MIN_SCAN_INTERVAL = 10
MAX_SCAN_INTERVAL = 300

# While a Bluetooth session stays open the logger stops uploading inverter data
# to the Deye Cloud, so by default the integration connects for each poll and
# releases the logger in between.
CONF_KEEP_CONNECTED = "keep_connected"
DEFAULT_KEEP_CONNECTED = False

# How long last good values survive failed polls, so one dropped exchange does
# not blank every entity.
STALE_TIMEOUT = 60  # seconds

REPLY_TIMEOUT = 5.0

# Key of the sensor that only Bluetooth entries have.
SIGNAL_STRENGTH = "signal_strength"

# How often the battery module slots are re-read to notice added or removed modules.
BATTERY_SCAN_INTERVAL = 300  # seconds

# Settings rarely change, so they are read less often than live values; a write
# refreshes them at once.
SETTINGS_INTERVAL = 60  # seconds

# The logger may answer from its cache for a few seconds after a write, so the
# read-back is retried until the new value shows up.
WRITE_VERIFY_TIMEOUT = 20.0  # seconds
WRITE_VERIFY_DELAY = 2.0  # seconds

# Polls in a row that must agree before the detected units of a reading change,
# so one snapshot taken across a load step cannot flip them.
UNIT_CHECK_POLLS = 3

# The logger does not answer large reads over Bluetooth.
MAX_BLOCK = 16

# Modbus TCP allows up to 125 registers per read; this is the size loggers are
# known to answer over Bluetooth.
TCP_MAX_BLOCK = 16
# When the inverter does not answer a request, the logger says so only after
# about 6 seconds, and answers nothing else until then.
TCP_REPLY_TIMEOUT = 10.0
DEFAULT_PORT = 502

# Loggers named AP_ plus 10 digits advertise no service, only this manufacturer data.
AP_MANUFACTURER_ID = 0x3030
AP_MANUFACTURER_DATA = b"\x30"

# Layout of the AP_ loggers: the same command characteristic under service FEE7,
# replies on FED6 as indications.
FEE7_SERVICE_UUID = "0000fee7-0000-1000-8000-00805f9b34fb"
FEE7_NOTIFY_CHAR = "0000fed6-0000-1000-8000-00805f9b34fb"
