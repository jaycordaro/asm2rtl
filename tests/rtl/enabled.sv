// Clock enable around the state register, synchronous active-low reset, synchronous clear, initial
module enabled (input logic clk, resetn, ce, clr, go, output logic [1:0] code, output logic hit);
  localparam A = 2'd0, B = 2'd2, C = 2'd3;
  reg [1:0] state = A, nextstate;
  initial hit = 0;
  always @(posedge clk)
    if (!resetn || clr) begin state <= A; hit <= 0; end
    else if (ce) begin
      state <= nextstate;
      if (state == C & go) hit <= !hit;
    end
  always @(*) begin
    nextstate = A;
    case (state)
      A: nextstate = go ? B : A;
      B: nextstate = C;
      C: if (go) nextstate = C;
    endcase
  end
  assign code = state;
endmodule
