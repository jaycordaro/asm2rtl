// States are bare numbers and the state register is a port
module literals (input clk, input reset_n, input [1:0] k, output reg [1:0] state, output tick);
  always @(posedge clk or negedge reset_n)
    if (reset_n == 1'b0) state <= 2'd0;
    else case (state)
      2'd0: if (k[0]) state <= 2'd1;
      2'd1, 2'd2: if (k == 2'd2) state <= state + 2'd1; else if (k == 2'd3) state <= 2'd0;
      default: state <= 2'd0;
    endcase
  assign tick = state == 2'd3 || (state[0] && k[1]);
endmodule
