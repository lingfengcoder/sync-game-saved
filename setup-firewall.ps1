# setup-firewall.ps1 - open the GameSaveP2PSync agent port (idempotent).
#
# Run as Administrator ONCE on each syncing Windows device.
# Registry model needs NO UDP rule (broadcast discovery was removed). The
# central registry runs on the NAS; devices connect to it OUTBOUND, so no
# inbound rule is needed here for it. This only opens the local agent's TCP
# port so OTHER registered devices can pull manifests/files from this machine.
#
# The shared token (X-Gss-Token) is the real access gate: without it a peer
# gets HTTP 403 even if it can reach the port. -RemoteAddress optionally
# narrows the rule to a subnet (e.g. 192.168.1.0/24); leave it empty to allow
# any source and rely on the token (recommended when syncing over EasyTier too).
#
# Usage:  powershell -NoProfile -ExecutionPolicy Bypass -File setup-firewall.ps1 `
#           [-HttpPort 47851] [-RemoteAddress 192.168.1.0/24]
param(
    [int]$HttpPort = 47851,
    [string]$RemoteAddress = ''
)
$ErrorActionPreference = 'Stop'

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw 'must run as Administrator' }

$name = 'GameSaveP2PSync Agent'
Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue | Remove-NetFirewallRule

$ruleArgs = @{
    DisplayName = $name
    Direction   = 'Inbound'
    Action      = 'Allow'
    Protocol    = 'TCP'
    LocalPort   = $HttpPort
    Description = "GameSaveP2PSync agent read-only save server (token-gated)"
}
if ($RemoteAddress) { $ruleArgs['RemoteAddress'] = $RemoteAddress }
New-NetFirewallRule @ruleArgs | Out-Null

Write-Host ("OK: allowed inbound TCP {0}{1} (rule '{2}')" -f $HttpPort, $(if ($RemoteAddress) { " from $RemoteAddress" } else { ' from any (token gate applies)' }), $name)
Write-Host 'Note: the registry (default port 47850) runs on the NAS - open its port there, not here.'