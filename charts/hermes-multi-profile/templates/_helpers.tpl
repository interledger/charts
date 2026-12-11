{{/*
Every object takes the release's name, so two teams can share a namespace.
*/}}
{{- define "hmp.fullname" -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "hmp.selectorLabels" -}}
app.kubernetes.io/name: hermes-multi-profile
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "hmp.labels" -}}
{{ include "hmp.selectorLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/version: {{ .Values.image.tag | quote }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{/*
The Secret that holds the team's credentials: an existing one, or the one the 1Password
item makes, or one named after the release that the deployment provides.
*/}}
{{- define "hmp.secretName" -}}
{{- .Values.secrets.existingSecret | default (include "hmp.fullname" .) -}}
{{- end -}}

{{/*
A profile name that is never installed. The catch-all route targets it when
botFather.unrouted is `reject`, and Hermes rejects a route to a missing profile.
*/}}
{{- define "hmp.unroutedProfile" -}}
unrouted-reject
{{- end -}}

{{/*
The command every profile runs to read the team's Secrets. profile-sync writes it into
each bot's config.yaml.
*/}}
{{- define "hmp.secretsCommand" -}}
/opt/hermes/.venv/bin/python -I -S /config/team-secrets.py /var/run/secrets/team /var/run/secrets/extra
{{- end -}}

{{/*
The ranges excluded from internet egress: the VPC, Cloud SQL and the node metadata
server.
*/}}
{{- define "hmp.internetExcept" -}}
- 10.0.0.0/8
- 172.16.0.0/12
- 192.168.0.0/16
- 169.254.0.0/16
{{- end -}}

{{- define "hmp.validate" -}}
{{- if and (eq .Values.model.provider "anthropic") (not (hasPrefix "claude-" .Values.model.name)) }}
{{- fail (printf "model.name %q is not a full Anthropic model ID (claude-...). Hermes passes it unchanged, so an alias fails every request." .Values.model.name) }}
{{- end }}
{{- if .Values.slack.enabled }}
{{- if not (regexMatch "^T[A-Z0-9]+$" .Values.slack.workspaceId) }}
{{- fail "slack.workspaceId is required when slack.enabled: the workspace ID (T...). Every route carries it." }}
{{- end }}
{{- range .Values.botFather.admins }}
{{- if not (and .user (regexMatch "^[UW][A-Z0-9]+$" (toString .user)) (or (not .dm) (hasPrefix "D" (toString .dm)))) }}
{{- fail "botFather.admins: each entry needs `user`, a member ID (U... or W...). `dm`, the ID (D...) of that user's direct message with the app, is optional." }}
{{- end }}
{{- end }}
{{- end }}
{{- if or (eq .Values.botFather.unrouted "default") (eq .Values.botFather.unrouted "botfather") }}
{{- fail "botFather.unrouted cannot be BotFather: unrouted messages would reach the admin bot. Use `reject` or a bot's name." }}
{{- end }}
{{- end -}}

{{/*
The container security context, shared by every container. With the pod security
context it meets the `restricted` Pod Security Standard.
*/}}
{{- define "hmp.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
{{- end -}}

{{/*
The environment every container that runs the hermes CLI needs.
*/}}
{{- define "hmp.hermesEnv" -}}
- name: HERMES_HOME
  value: /opt/data
# Fixed here, never from a profile: managed scope is only as strong as this path.
- name: HERMES_MANAGED_DIR
  value: /etc/hermes
- name: HOME
  value: /opt/data/home
{{- end -}}
{{/*
The sync containers: the init container's first pass and the loop next to the gateway.
They run the hermes CLI against the same volume, managed scope and Secrets.
*/}}
{{- define "hmp.syncContainer" -}}
image: "{{ .Values.image.repository }}:{{ .Values.image.tag }}"
imagePullPolicy: {{ .Values.image.pullPolicy }}
securityContext:
  {{- include "hmp.containerSecurityContext" . | nindent 2 }}
env:
  {{- include "hmp.hermesEnv" . | nindent 2 }}
resources:
  requests:
    cpu: 10m
    memory: 64Mi
  limits:
    cpu: 500m
    memory: 512Mi
volumeMounts:
  - name: data
    mountPath: /opt/data
  - name: config
    mountPath: /config
    readOnly: true
  - name: managed
    mountPath: /etc/hermes
    readOnly: true
  - name: team
    mountPath: /var/run/secrets/team
    readOnly: true
  - name: tmp
    mountPath: /tmp
{{- end -}}

{{/*
What BotFather knows about this deployment, appended to its instructions.
*/}}
{{- define "hmp.botfatherContext" -}}
{{- $allowed := compact (splitList "," (.Values.slack.allowedUsers | replace " " "")) -}}
## This deployment

- Deployment: Helm release `{{ .Release.Name }}` in Kubernetes namespace `{{ .Release.Namespace }}`.
{{- if .Values.slack.enabled }}
- Slack workspace: `{{ .Values.slack.workspaceId | default "not set" }}`.
{{- end }}
- Admins, who may talk to you (Slack member IDs; mention one as `<@ID>`):
{{- range .Values.botFather.admins }} `{{ .user }}`{{ end }}{{ if not .Values.botFather.admins }} none{{ end }}.
{{- if .Values.slack.allowAllUsers }}
- Every member of the Slack workspace may use the team's Slack app. The routes decide
  which bot answers whom.
{{- else }}
- Users allowed to use the team's Slack app, and so the only users a bot's routes can
  serve:{{ range $allowed }} `{{ . }}`{{ end }}{{ if not $allowed }} none{{ end }}.
  To allow another user, the deployment's `slack.allowedUsers` value must change: say
  so in the pull request.
{{- end }}
- Bots answer with the model `{{ .Values.model.name }}` unless their config.yaml names another.
{{- end -}}
