"""App Transport Security must let the app reach a server over Tailscale.

iOS treats tailnet addresses (100.64.0.0/10) as public, so NSAllowsLocalNetworking
alone fails the pinned HTTPS connection with a TLS error once the phone is away
from the server's network. The app pins the server certificate itself.
"""
import pathlib
import plistlib

info = plistlib.loads((pathlib.Path(__file__).parent.parent / 'Info.plist').read_bytes())
ats = info['NSAppTransportSecurity']
assert ats.get('NSAllowsLocalNetworking') is True, ats
assert 'NSAllowsArbitraryLoads' not in ats, ats
assert ats['NSExceptionDomains']['100.64.0.0/10'] == {'NSExceptionAllowsInsecureHTTPLoads': True}, ats
print('info plist checks passed')
