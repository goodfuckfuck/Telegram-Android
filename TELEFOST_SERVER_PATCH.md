# Telefost Server Redirect Patch

## Goal
Redirect all Telegram traffic to your custom backend:
**https://telefost-api.onrender.com**

## What is already done
- `TMessagesProj/src/main/java/org/telegram/messenger/BuildVars.java` updated with `API_BASE_URL`

## What needs to be changed manually

### 1. Native datacenter addresses (required)
File: `TMessagesProj/jni/tgnet/ConnectionsManager.cpp`

Find the function `ConnectionsManager::initDatacenters()` and replace the hardcoded Telegram DC IPs with your server.

Example of what to look for (approximate):
```cpp
void ConnectionsManager::initDatacenters() {
    Datacenter *datacenter = new Datacenter(instanceNum, 1);
    datacenter->addAddressAndPort("149.154.175.50", 443, 0, "");
    // ... more DCs
    datacenters[1] = datacenter;
}
```

Replace all addresses with your server (you need the IP or domain that your backend listens on for MTProto).

### 2. Optional: Force single DC
In the same file, you can force all connections to go through one address.

### 3. After editing
1. Commit the changes
2. Push to `master`
3. GitHub Actions will build a new APK

## Notes
- Your backend must speak MTProto if you want the official client to work without further modifications.
- If your backend is a simple HTTP API, a full client rewrite (not just server redirect) is required.

## Current CI
APK builds automatically on push to `master`.
Releases: https://github.com/goodfuckfuck/Telegram-Android/releases
