{{- define "gw.labels" -}}
app.kubernetes.io/part-of: llm-gateway
app.kubernetes.io/managed-by: argocd
{{- end -}}

{{- define "gw.deliveryNamespaces" -}}
{{- $ns := list -}}
{{- range .Values.tenants -}}{{- if .deliverTo -}}{{- $ns = append $ns .deliverTo.namespace -}}{{- end -}}{{- end -}}
{{- $ns | uniq | toJson -}}
{{- end -}}
