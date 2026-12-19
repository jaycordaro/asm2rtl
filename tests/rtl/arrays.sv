// Arrays: cleared by loop, kept in reset, never reset, fed by combinational signals, 2-D, old-style loop variable
module arrays #(parameter int N = 5, parameter int W = 8) (
    input logic clk, rst_n, go, input logic [W-1:0] d, input logic [2:0] a,
    output logic [W-1:0] q, r, s, output logic [W-1:0] t, output logic busy);
  typedef enum logic [1:0] {S_IDLE, S_LOAD, S_MIX, S_OUT} st_t;
  st_t state;
  logic [W-1:0] sh [N], keep [0:7], ram [8], two [2][3];
  logic [W-1:0] w [N];
  logic [W-1:0] bus;
  logic [2:0] n;
  integer j;
  always_comb begin
    bus = '0;
    for (int i = 0; i < N; i++) w[i] = '0;
    case (state)
      S_LOAD: bus = d ^ {5'd0, n};
      S_MIX: begin
        for (int i = 0; i < N; i++) w[i] = sh[i] + W'(i);
        if (go) for (int i = 1; i < N; i++) w[i] = w[i-1] ^ sh[i];
        bus = w[N-1];
      end
      default: ;
    endcase
  end
  always_ff @(posedge clk or negedge rst_n)
    if (!rst_n) begin
      state <= S_IDLE; n <= '0;
      for (int i = 0; i < N; i++) sh[i] <= '0;
      for (int i = 0; i < 2; i++) for (int k = 0; k < 3; k++) two[i][k] <= 8'd1;
    end else case (state)
      S_IDLE: if (go) begin state <= S_LOAD; n <= '0; end
      S_LOAD: begin
        for (j = 0; j < N-1; j = j + 1) sh[j] <= sh[j+1];
        sh[N-1] <= bus;
        n <= n + 1'b1;
        if (n == 3'd7) state <= S_MIX;
      end
      S_MIX: begin
        for (int i = 0; i < N; i++) begin
          if (w[i][0]) sh[i] <= w[i];
          else sh[i] <= sh[N-1-i];
        end
        for (int i = 0; i < 2; i++) for (int k = 0; k < 3; k++) two[i][k] <= two[1-i][2-k] + sh[k];
        state <= go ? S_OUT : S_MIX;
      end
      S_OUT: begin n <= n + 1'b1; if (&n) state <= S_IDLE; end
    endcase
  always_ff @(posedge clk) if (rst_n && state == S_LOAD) keep[n] <= d;
  always_ff @(posedge clk) if (state == S_LOAD) ram[n] <= bus;
  assign q = sh[0] ^ sh[N-1];
  assign r = keep[a];
  assign s = ram[a] ^ bus;
  assign t = two[a[0]][a[2:1] == 2'd3 ? 0 : a[2:1]];
  assign busy = state != S_IDLE;
endmodule
