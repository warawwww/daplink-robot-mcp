//! Synthetic data layout for offline tests. This binary is not a runnable board image.
#![no_std]
#![no_main]
#[panic_handler]
fn panic(_: &core::panic::PanicInfo) -> ! {
    loop {}
}
#[repr(C)]
pub struct Drive {
    pub speed_rpm: i32,
    pub torque: f32,
    pub samples: [u16; 3],
    pub blocked: *mut u32,
}
#[used]
#[no_mangle]
pub static mut DRIVE: Drive = Drive {
    speed_rpm: 0,
    torque: 0.0,
    samples: [0; 3],
    blocked: core::ptr::null_mut(),
};
#[used]
#[no_mangle]
pub static mut COUNT: u32 = 0;
#[used]
#[no_mangle]
pub static mut OTHER: u8 = 1;
#[no_mangle]
pub extern "C" fn start() -> ! {
    loop {}
}

#[repr(C)]
pub struct Header {
    magic: [u8; 16],
    up: u32,
    down: u32,
    name: *const u8,
    buffer: *const u8,
    size: u32,
    write: u32,
    read: u32,
    flags: u32,
}

#[used]
#[no_mangle]
pub static mut defmt_rtt4NAME: [u8; 6] = *b"defmt\0";

#[used]
#[no_mangle]
pub static mut defmt_rtt6BUFFER: [u32; 16] = [0; 16];

#[used]
#[no_mangle]
pub static mut _SEGGER_RTT: Header = Header {
    magic: *b"SEGGER RTT\0\0\0\0\0\0",
    up: 1,
    down: 0,
    name: core::ptr::addr_of!(defmt_rtt4NAME).cast(),
    buffer: core::ptr::addr_of!(defmt_rtt6BUFFER).cast(),
    size: 64,
    write: 0,
    read: 0,
    flags: 1,
};

// A single zero-argument event for the decoder integration test.
#[used]
#[link_section = ".defmt.event"]
#[export_name = r#"{"package":"cart","tag":"defmt_info","data":"demo ready","disambiguator":"1","crate_name":"cart"}"#]
pub static EVENT: u8 = 0;
#[used]
#[link_section = ".defmt.meta"]
#[export_name = "_defmt_version_ = 4"]
pub static VERSION: u8 = 0;
#[used]
#[link_section = ".defmt.meta"]
#[export_name = "_defmt_encoding_ = rzcobs"]
pub static ENCODING: u8 = 0;
