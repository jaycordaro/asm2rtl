// Verilog-95 style: ports declared in the body, parameter states, #1 delays, sensitivity lists
module verilog95 (clk, rst_n, start, stop, d, busy, done, count, q);
  input        clk, rst_n;
  input        start, stop;
  input  [3:0] d;
  output       busy, done;
  output [3:0] count;
  output       q;
  reg          busy, done;
  reg    [3:0] count;
  parameter IDLE = 2'b00, RUN = 2'b01, WAIT = 2'b11, FIN = 2'b10;
  reg [1:0] cs, ns;

  always @(posedge clk or negedge rst_n)
    if (~rst_n) cs <= #1 IDLE;
    else        cs <= #1 ns;

  always @(cs or start or stop or count)
  begin
    ns = 2'bxx;
    busy = 1'b0;
    done = 1'b0;
    case (cs)
      IDLE: if (start) ns = RUN; else ns = IDLE;
      RUN: begin
        busy = 1'b1;
        if (stop) ns = FIN;
        else if (count == 4'd9) ns = WAIT;
        else ns = RUN;
      end
      WAIT: begin busy = 1'b1; if (!start) ns = FIN; else ns = WAIT; end
      FIN: begin done = 1'b1; ns = IDLE; end
    endcase
  end

  always @(posedge clk or negedge rst_n)
    if (!rst_n) count <= #1 0;
    else if (cs == IDLE) count <= #1 d;
    else if (cs == RUN) count <= #1 count + 1;

  assign q = (cs == RUN) & ~stop;
endmodule
