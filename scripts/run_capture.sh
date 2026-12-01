#!/bin/bash
# Pixel Starships mitmproxy capture runner
# Captures GetLatestVersion4, DeviceLogin17, CollectMarker2, RebuildAmmo3, UserEmailPasswordAuthorize4

set -euo pipefail

CAPTURE_DIR="/tmp/pss_capture"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
CAPTURE_FILE="${CAPTURE_DIR}/pss_capture_${TIMESTAMP}.json"
MITMPROXY_PORT=8080

mkdir -p "${CAPTURE_DIR}"

echo "Starting mitmproxy on port ${MITMPROXY_PORT}"
echo "Capture file: ${CAPTURE_FILE}"
echo ""
echo "=== SETUP INSTRUCTIONS ==="
echo "1. On your iOS device / macOS running Pixel Starships:"
echo "   Settings -> Wi-Fi -> [Your Network] -> Configure Proxy -> Manual"
echo "   Server: $(ipconfig getifaddr en0 2>/dev/null || hostname -I | awk '{print $1}')"
echo "   Port: ${MITMPROXY_PORT}"
echo ""
echo "2. Install mitmproxy CA certificate:"
echo "   Open http://mitm.it in Safari on the device"
echo "   Download and install the certificate for iOS/Android"
echo "   Settings -> General -> About -> Certificate Trust Settings -> Enable mitmproxy"
echo ""
echo "3. Launch Pixel Starships and perform actions to trigger endpoints:"
echo "   - Login (DeviceLogin17)"
echo "   - Enter galaxy (GetLatestVersion4)"
echo "   - Collect markers (CollectMarker2)"
echo "   - Rebuild ammo (RebuildAmmo3)"
echo "   - Email/password login if testing (UserEmailPasswordAuthorize4)"
echo "   - Purchase Scorched Pod (PurchaseCatalog2)"
echo "   - Get catalog quantities (GetCatalogQuantity)"
echo "   - Buy dropship mineral crew (CollectDailyReward2 with dailyRewardStatus=CommonCrew)"
echo ""
echo "4. Press Ctrl+C here to stop capture and save"
echo ""

# mitmproxy addon script — writes each capture incrementally so Ctrl+C still saves data
ADDON_SCRIPT=$(cat << 'EOF'
import json
import mitmproxy.http
from mitmproxy import ctx

TARGET_HOST = "api.pixelstarships.com"
TARGET_PATHS = [
    "/SettingService/GetLatestVersion4",
    "/UserService/DeviceLogin17",
    "/GalaxyService/CollectMarker2",
    "/RoomService/RebuildAmmo3",
    "/UserService/UserEmailPasswordAuthorize4",
    "/ShopService/PurchaseCatalog2",
    "/LibeOpsService/GetCatalogQuantity",
    "/UserService/CollectDailyReward2",
]

class CaptureChecksumInputs:
    def __init__(self):
        self.output_file = None
        self.count = 0
    
    def _get_output_file(self):
        if self.output_file is None:
            self.output_file = ctx.options.get("capture_file", "/tmp/pss_capture.json")
            # Truncate on first write
            with open(self.output_file, "w") as f:
                f.write("[\n")
        return self.output_file
    
    def _write_entry(self, entry_type, entry):
        output_file = self._get_output_file()
        # Pretty-print each entry on its own line
        line = json.dumps([entry_type, entry], separators=(",", ":"))
        with open(output_file, "a") as f:
            if self.count > 0:
                f.write(",\n")
            f.write("  " + line)
        self.count += 1
        ctx.log.info(f"Captured {entry_type}: {entry.get('path', entry.get('status_code', ''))} (total: {self.count})")
    
    def request(self, flow: mitmproxy.http.HTTPFlow):
        if flow.request.host != TARGET_HOST:
            return
        
        path = flow.request.path
        if not any(p in path for p in TARGET_PATHS):
            return
        
        entry = {
            "timestamp": flow.request.timestamp_start,
            "method": flow.request.method,
            "url": flow.request.url,
            "path": path,
            "headers": dict(flow.request.headers),
            "query": dict(flow.request.query),
        }
        
        if flow.request.content:
            try:
                if flow.request.headers.get("content-type", "").startswith("application/json"):
                    entry["json"] = json.loads(flow.request.content)
                else:
                    entry["form"] = dict(flow.request.urlencoded_form)
            except Exception:
                entry["body_raw"] = flow.request.content.decode('utf-8', errors='ignore')[:500]
        
        self._write_entry("request", entry)
    
    def response(self, flow: mitmproxy.http.HTTPFlow):
        if flow.request.host != TARGET_HOST:
            return
        
        path = flow.request.path
        if not any(p in path for p in TARGET_PATHS):
            return
        
        entry = {
            "timestamp": flow.response.timestamp_start,
            "status_code": flow.response.status_code,
            "headers": dict(flow.response.headers),
        }
        
        if flow.response.content:
            try:
                entry["text"] = flow.response.content.decode('utf-8', errors='ignore')
            except Exception:
                entry["body_raw"] = str(flow.response.content)[:500]
        
        self._write_entry("response", entry)
    
    def done(self):
        output_file = ctx.options.get("capture_file", "/tmp/pss_capture.json")
        # Close the JSON array
        with open(output_file, "a") as f:
            f.write("\n]\n")
        ctx.log.info(f"Capture complete: {self.count} entries saved to {output_file}")

addons = [CaptureChecksumInputs()]
EOF
)

echo "${ADDON_SCRIPT}" > /tmp/capture_addon.py

# Run mitmproxy with the addon
mitmproxy -p ${MITMPROXY_PORT} -s /tmp/capture_addon.py --set capture_file="${CAPTURE_FILE}" --ssl-insecure --no-http2