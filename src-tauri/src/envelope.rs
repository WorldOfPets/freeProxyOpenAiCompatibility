use serde_json::{json, Value};

/// Wrap `data` in the `freeproxy-ctl` success envelope shape.
pub fn success(command: &str, data: Value) -> Value {
    json!({
        "schema_version": 1,
        "ok": true,
        "command": command,
        "data": data,
        "warnings": [],
    })
}

/// Build a typed error envelope in the `freeproxy-ctl` shape.
pub fn error(
    command: &str,
    code: &str,
    message: &str,
    hint: Option<&str>,
    details: Value,
) -> Value {
    json!({
        "schema_version": 1,
        "ok": false,
        "command": command,
        "error": {
            "code": code,
            "message": message,
            "hint": hint,
            "details": details,
        },
    })
}

/// Parse and validate exactly one `freeproxy-ctl` envelope from stdout.
pub fn parse_ctl_envelope(stdout: &[u8]) -> Option<Value> {
    let text = std::str::from_utf8(stdout).ok()?;
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return None;
    }
    let value: Value = serde_json::from_str(trimmed).ok()?;
    let object = value.as_object()?;
    if object.get("schema_version")?.as_i64()? != 1 {
        return None;
    }
    if !object.get("ok")?.is_boolean() {
        return None;
    }
    if !object.get("command")?.is_string() {
        return None;
    }
    Some(value)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn success_envelope_has_contract_fields() {
        let value = success("gateway_status", json!({"running": true}));
        assert_eq!(value["schema_version"], 1);
        assert_eq!(value["ok"], true);
        assert_eq!(value["command"], "gateway_status");
        assert_eq!(value["data"]["running"], true);
        assert_eq!(value["warnings"], json!([]));
    }

    #[test]
    fn error_envelope_has_contract_fields() {
        let value = error(
            "gateway_start",
            "backend_unavailable",
            "cannot spawn",
            Some("retry"),
            json!({"port": 8080}),
        );
        assert_eq!(value["schema_version"], 1);
        assert_eq!(value["ok"], false);
        assert_eq!(value["command"], "gateway_start");
        assert_eq!(value["error"]["code"], "backend_unavailable");
        assert_eq!(value["error"]["message"], "cannot spawn");
        assert_eq!(value["error"]["hint"], "retry");
        assert_eq!(value["error"]["details"]["port"], 8080);
    }

    #[test]
    fn parse_ctl_envelope_accepts_single_object_with_trailing_newline() {
        let raw = br#"{"schema_version":1,"ok":true,"command":"status","data":{},"warnings":[]}
"#;
        let parsed = parse_ctl_envelope(raw).expect("valid envelope");
        assert_eq!(parsed["command"], "status");
    }

    #[test]
    fn parse_ctl_envelope_accepts_error_envelope() {
        let raw = br#"{"schema_version":1,"ok":false,"command":"start","error":{"code":"port_in_use","message":"busy","hint":null,"details":{}}}"#;
        let parsed = parse_ctl_envelope(raw).expect("valid error envelope");
        assert_eq!(parsed["ok"], false);
        assert_eq!(parsed["error"]["code"], "port_in_use");
    }

    #[test]
    fn parse_ctl_envelope_rejects_malformed_or_extra_output() {
        for raw in [
            &b""[..],
            b"not json",
            b"{}",
            br#"{"schema_version":2,"ok":true,"command":"status"}"#,
            br#"{"schema_version":1,"ok":"yes","command":"status"}"#,
            br#"{"schema_version":1,"ok":true}"#,
            br#"{"schema_version":1,"ok":true,"command":"status"} trailing"#,
            br#"{"schema_version":1,"ok":true,"command":"status"}{"a":1}"#,
        ] {
            assert!(parse_ctl_envelope(raw).is_none(), "must reject {:?}", raw);
        }
    }
}
