//! ARCHON depuis Rust (reqwest) : jeton côté serveur, envoi en arrière-plan, suivi, webhooks.
//!
//!     cargo run --manifest-path exemples/integration/rust/Cargo.toml -- \
//!         http://127.0.0.1:8080 ark_... video.mp4 user-42-video.mp4
use std::{env, error::Error, fs::File, thread, time::Duration};

use hmac::{Hmac, Mac};
use reqwest::blocking::{Body, Client};
use serde_json::{json, Value};
use sha2::Sha256;

type Result<T> = std::result::Result<T, Box<dyn Error>>;

struct Archon {
    http: Client,
    server: String,
    credential: String, // clé d'API (backend) ou jeton atk_... (application)
}

impl Archon {
    fn new(server: &str, credential: &str) -> Self {
        let http = Client::builder().timeout(None).build().expect("client");
        Archon { http, server: server.trim_end_matches('/').into(), credential: credential.into() }
    }

    fn check(response: reqwest::blocking::Response) -> Result<(u16, Value)> {
        let status = response.status();
        let text = response.text()?;
        if !status.is_success() {
            return Err(format!("HTTP {status}: {text}").into());
        }
        Ok((status.as_u16(), if text.is_empty() { Value::Null } else { serde_json::from_str(&text)? }))
    }

    /// Backend : jeton limité aux fichiers user-ID-*.
    fn create_token(&self, user_id: u64, ttl: u64) -> Result<String> {
        let body = json!({"scopes": ["upload", "read"], "names": [format!("user-{user_id}-*")],
                          "processing": "background", "ttl": ttl});
        let request = self.http.post(format!("{}/v1/tokens", self.server)).bearer_auth(&self.credential).json(&body);
        Ok(Self::check(request.send()?)?.1["token"].as_str().unwrap_or_default().into())
    }

    /// Envoi en flux ; si le service répond 202, attend la fin de la compression.
    fn upload(&self, path: &str, name: &str) -> Result<Value> {
        let file = File::open(path)?;
        let size = file.metadata()?.len();
        let url = format!("{}/v1/files/{}?background=1", self.server, urlencode(name));
        let request = self.http.put(url).bearer_auth(&self.credential).body(Body::sized(file, size));
        let (status, mut job) = Self::check(request.send()?)?;
        if status != 202 {
            return Ok(job);
        }
        loop {
            thread::sleep(Duration::from_millis(500));
            let url = format!("{}/v1/jobs/{}", self.server, job["id"].as_str().unwrap_or_default());
            job = Self::check(self.http.get(url).bearer_auth(&self.credential).send()?)?.1;
            println!("  tâche {} : {}", job["id"].as_str().unwrap_or_default(), job["status"].as_str().unwrap_or_default());
            match job["status"].as_str() {
                Some("done") => return Ok(job["result"].clone()),
                Some("failed") | Some("cancelled") => return Err(format!("tâche : {}", job["error"]).into()),
                _ => {}
            }
        }
    }
}

/// Webhook : X-Archon-Signature = t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>." + corps)>.
pub fn verify_signature(secret: &[u8], body: &[u8], header: &str, now: u64) -> bool {
    let field = |key: &str| header.split(',').find_map(|part| part.strip_prefix(key)?.strip_prefix('='));
    let (Some(t), Some(v1)) = (field("t"), field("v1")) else { return false };
    let Ok(timestamp) = t.parse::<u64>() else { return false };
    if now.abs_diff(timestamp) > 300 {
        return false;
    }
    let mut mac = Hmac::<Sha256>::new_from_slice(secret).expect("any key size");
    mac.update(format!("{t}.").as_bytes());
    mac.update(body);
    hex::decode(v1).map(|given| mac.verify_slice(&given).is_ok()).unwrap_or(false)
}

fn urlencode(value: &str) -> String {
    value.bytes().map(|byte| match byte {
        b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => (byte as char).to_string(),
        _ => format!("%{byte:02X}"),
    }).collect()
}

fn main() -> Result<()> {
    let args: Vec<String> = env::args().collect();
    let [_, server, api_key, path, name] = args.as_slice() else {
        return Err("usage: archon-example URL API_KEY FILE NAME".into());
    };
    let token = Archon::new(server, api_key).create_token(42, 900)?;
    let stored = Archon::new(server, &token).upload(path, name)?;
    println!("stocké {} : {} -> {} octets", stored["name"].as_str().unwrap_or_default(), stored["size"], stored["stored_size"]);
    println!("lecture : {}/v1/files/{}?token={token}", server.trim_end_matches('/'), urlencode(name));
    Ok(())
}
