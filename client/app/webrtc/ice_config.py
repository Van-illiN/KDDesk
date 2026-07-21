"""Builds an aiortc ``RTCConfiguration`` from the ICE servers the signaling
server sends with its REGISTER ack (project plan, stage 7.0) - see
shared/protocol.py's ``IceServersPayload`` and
signaling-server/app/turn_credentials.py for where that list comes from.

Shared by HostSession and ControllerSession so the "payload -> RTCConfiguration"
logic isn't duplicated between them.

Falls back to the previous hardcoded Google STUN server if the signaling
server sent an empty list or no payload at all (an older server, from
before this stage, or one with STUN/TURN env vars unset) - this must not
break the existing LAN/VPN-only setups, which is the only way this can be
tested before a VPS/coturn exist (project plan, stage 7).
"""

from aiortc import RTCConfiguration, RTCIceServer
from protocol import IceServersPayload

_DEFAULT_ICE_CONFIGURATION = RTCConfiguration(
    iceServers=[RTCIceServer("stun:stun.l.google.com:19302")]
)


def build_rtc_configuration(payload: IceServersPayload | None) -> RTCConfiguration:
    if payload is None or not payload.servers:
        return _DEFAULT_ICE_CONFIGURATION
    return RTCConfiguration(
        iceServers=[
            RTCIceServer(urls=entry.urls, username=entry.username, credential=entry.credential)
            for entry in payload.servers
        ]
    )
