ENTRY(start)
SECTIONS {
    /DISCARD/ : { *(.ARM.exidx*) *(.ARM.extab*) }
    .vector_table 0x08000000 : { LONG(0x20011000) LONG(0x08000041) . += 56; }
    .text : { *(.text .text.*) . += 256; }
    .rodata : { *(.rodata .rodata.*) . += 128; }
    .data 0x20000000 : { KEEP(*(.data .data.*)) }
    .defmt 0 (INFO) : { . += 1; KEEP(*(.defmt.event)) KEEP(*(.defmt.meta)) }
    .bss 0x20000100 : { KEEP(*(.bss .bss.*)) }
}
