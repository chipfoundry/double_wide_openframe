// Metal-only pad-ring slices and art/logo cells (0 devices) so LVS_IGNORE stays empty.
module sky130_ef_io__connect_vcchib_vccd_and_vswitch_vddio_slice_20um (
    inout AMUXBUS_A, inout AMUXBUS_B,
    inout VSSA, inout VDDA, inout VSWITCH, inout VDDIO_Q,
    inout VCCHIB, inout VDDIO, inout VCCD, inout VSSIO,
    inout VSSD, inout VSSIO_Q
);
    assign VCCHIB  = VCCD;
    assign VSWITCH = VDDIO;
endmodule

module sky130_ef_io__disconnect_vdda_slice_5um (
    inout AMUXBUS_A, inout AMUXBUS_B,
    inout VSSA, inout VDDA, inout VSWITCH, inout VDDIO_Q,
    inout VCCHIB, inout VDDIO, inout VCCD, inout VSSIO,
    inout VSSD, inout VSSIO_Q
);
endmodule

module dw_openframe_motto (); endmodule
module logo_dw_openframe (); endmodule
module open_source (); endmodule
module user_id_textblock (); endmodule
