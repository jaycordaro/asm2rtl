// One-hot with state bit indices and a reversed case
module onehot_index (input logic go, ws, clk, rst_n, output logic rd, ds);
  parameter IDLE = 0, READ = 1, DLY = 2, DONE = 3;
  logic [3:0] state, next;
  always_ff @(posedge clk, negedge rst_n)
    if (!rst_n) begin state <= '0; state[IDLE] <= 1'b1; end
    else state <= next;
  always_comb begin
    next = '0;
    rd = 0; ds = 0;
    case (1'b1)
      state[IDLE]: if (go) next[READ] = 1'b1; else next[IDLE] = 1'b1;
      state[READ]: begin rd = 1; next[DLY] = 1'b1; end
      state[DLY]:  begin rd = 1; if (!ws) next[DONE] = 1'b1; else next[READ] = 1'b1; end
      state[DONE]: begin ds = 1; next[IDLE] = 1'b1; end
    endcase
  end
endmodule
