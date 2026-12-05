{{/*
gateway.authBypass — normalised GATEWAY_AUTH_BYPASS value ("true"/"false").

The gateway treats "true" and "1" as bypass on (auth/middleware.rs).  With
bypass on, any non-guest bearer token becomes user 0 with admin rights, so
the chart refuses to render it unless the operator also sets the top-level
DEV ONLY acknowledgement `allowInsecureAuthBypass: true`.  This is checked
regardless of service type: a kind NodePort is bound to 0.0.0.0 on the host.

Accepts strings or booleans (`--set env.authBypass=true` yields a bool).
*/}}
{{- define "gateway.authBypass" -}}
{{- $bypass := has (toString .Values.env.authBypass | lower | trim) (list "true" "1") -}}
{{- $ack := eq (toString .Values.allowInsecureAuthBypass | lower | trim) "true" -}}
{{- if and $bypass (not $ack) -}}
{{- fail "env.authBypass=true is DEV ONLY (any non-guest token becomes admin user 0); set allowInsecureAuthBypass=true to acknowledge, or set env.authBypass=false" -}}
{{- end -}}
{{- ternary "true" "false" $bypass -}}
{{- end -}}
