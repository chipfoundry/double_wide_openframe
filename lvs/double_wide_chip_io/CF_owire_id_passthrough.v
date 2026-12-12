// Pass-through LVS model for the default CF_owire_id placeholder GDS, which
// shorts each of the 13 GPIO-0 user controls to its pad pin on met3.
module CF_owire_id (
    input  gpio_out_user,        output gpio_out_pin,
    input  gpio_oeb_user,        output gpio_oeb_pin,
    input  gpio_inp_dis_user,    output gpio_inp_dis_pin,
    input  gpio_ib_mode_sel_user, output gpio_ib_mode_sel_pin,
    input  gpio_vtrip_sel_user,  output gpio_vtrip_sel_pin,
    input  gpio_slow_sel_user,   output gpio_slow_sel_pin,
    input  gpio_holdover_user,   output gpio_holdover_pin,
    input  gpio_analog_en_user,  output gpio_analog_en_pin,
    input  gpio_analog_sel_user, output gpio_analog_sel_pin,
    input  gpio_analog_pol_user, output gpio_analog_pol_pin,
    input  gpio_dm0_user,        output gpio_dm0_pin,
    input  gpio_dm1_user,        output gpio_dm1_pin,
    input  gpio_dm2_user,        output gpio_dm2_pin,
    input  chip_reset_n,
    input  gpio_in_pin,
    input  [31:0] mask_rev,
    inout  VPWR,
    inout  VGND
);
    assign gpio_out_pin         = gpio_out_user;
    assign gpio_oeb_pin         = gpio_oeb_user;
    assign gpio_inp_dis_pin     = gpio_inp_dis_user;
    assign gpio_ib_mode_sel_pin = gpio_ib_mode_sel_user;
    assign gpio_vtrip_sel_pin   = gpio_vtrip_sel_user;
    assign gpio_slow_sel_pin    = gpio_slow_sel_user;
    assign gpio_holdover_pin    = gpio_holdover_user;
    assign gpio_analog_en_pin   = gpio_analog_en_user;
    assign gpio_analog_sel_pin  = gpio_analog_sel_user;
    assign gpio_analog_pol_pin  = gpio_analog_pol_user;
    assign gpio_dm0_pin         = gpio_dm0_user;
    assign gpio_dm1_pin         = gpio_dm1_user;
    assign gpio_dm2_pin         = gpio_dm2_user;
endmodule
