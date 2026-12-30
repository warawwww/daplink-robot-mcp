//! Decode only. This program never opens a probe.
#![forbid(unsafe_code)]

use defmt_decoder::{DecodeError, Encoding, Table};
use serde_json::json;
use std::io::{self, Read};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut input = io::stdin().lock();
    let mut size = [0u8; 4];
    input.read_exact(&mut size)?;
    let size = u32::from_le_bytes(size);
    if size > 64 * 1024 * 1024 {
        return Err("Oversized ELF".into());
    }
    let mut elf = vec![0u8; size as usize];
    input.read_exact(&mut elf)?;
    let table = Table::parse(&elf)?.ok_or("ELF has no defmt table")?;
    if !matches!(table.encoding(), Encoding::Rzcobs) {
        return Err("Expected defmt rzCOBS".into());
    }
    let mut bytes = Vec::new();
    input.take(24576).read_to_end(&mut bytes)?;
    let mut stream = table.new_stream_decoder();
    stream.received(&bytes);
    let mut frames = Vec::new();
    let mut malformed = 0;
    loop {
        match stream.decode() {
            Ok(frame) => frames.push(json!({
                "level":frame.level().map(|level|format!("{level:?}")),
                "timestamp":frame.display_timestamp().map(|ts|ts.to_string()),
                "message":frame.display_message().to_string().chars().take(1024).collect::<String>()
            })),
            Err(DecodeError::Malformed) => malformed += 1,
            Err(DecodeError::UnexpectedEof) => break,
        }
    }
    println!("{}", json!({"frames":frames, "malformed":malformed}));
    Ok(())
}
