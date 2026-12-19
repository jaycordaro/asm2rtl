package power_pkg;
  typedef enum logic [1:0] {P_OFF = 2'd1, P_ON = 2'd3, P_HOT = 2'd0} power_t;
  localparam LIMIT = 4'd11;
endpackage
module packaged import power_pkg::*; (input logic clk, rst_n, btn, input logic [3:0] temp,
                                      output logic led, fan);
  power_t ps, ns;
  always_ff @(posedge clk or negedge rst_n) if (!rst_n) ps <= power_pkg::P_OFF; else ps <= ns;
  always_comb begin
    ns = ps;
    case (ps)
      P_OFF: if (btn) ns = P_ON;
      P_ON:  if (temp > power_pkg::LIMIT) ns = P_HOT; else if (btn) ns = P_OFF;
      P_HOT: if (temp < LIMIT - 4'd4) ns = P_ON;
      default: ns = P_OFF;
    endcase
  end
  assign led = ps != P_OFF;
  assign fan = ps == P_HOT;
endmodule
