// Outputs registered from the next state
module three_process (input logic clk, reset, a, b, output logic x, y, output logic [1:0] n);
  typedef enum logic [1:0] {S_IDLE, S_A, S_B} state_e;
  state_e current_state, next_state;
  always_ff @(posedge clk or posedge reset)
    if (reset) current_state <= S_IDLE; else current_state <= next_state;
  always_comb begin
    unique case (current_state)
      S_IDLE:  next_state = a ? S_A : b ? S_B : S_IDLE;
      S_A:     next_state = (a && b) ? S_B : S_A;
      S_B:     next_state = b ? S_B : S_IDLE;
      default: next_state = S_IDLE;
    endcase
  end
  always_ff @(posedge clk or posedge reset)
    if (reset) begin x <= 0; y <= 1; n <= '0; end
    else begin
      x <= next_state == S_A;
      if (next_state == S_B && current_state != S_B) begin y <= ~y; n <= n + 1'b1; end
    end
endmodule
