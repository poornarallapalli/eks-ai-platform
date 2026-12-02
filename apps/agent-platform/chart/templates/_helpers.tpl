{{- define "agents.pools" -}}
{{- $m := dict -}}
{{- range $rt, $cfg := .Values.runtimes -}}{{- $_ := set $m $rt $cfg.pool -}}{{- end -}}
{{- $m | toJson -}}
{{- end -}}
