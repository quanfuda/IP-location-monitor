from setuptools import setup
setup(
    app=["ip_location_monitor.py"],
    options={"py2app": {
        "argv_emulation": False,
        "plist": {"LSUIElement": True, "CFBundleName": "IP-Monitor",
                  "CFBundleDisplayName": "IP 位置监控",
                  "CFBundleIdentifier": "com.geopin.iplocationmonitor",
                  "CFBundleVersion": "2.1"},
        "packages": ["rumps", "requests", "certifi"],
    }},
)
