// Two handshaking state machines in one module
module two_machines (input logic clk, rst, go, output logic req, ack, done, output logic [1:0] w);
  typedef enum logic [1:0] {M_IDLE, M_REQ, M_BUSY} mst_t;
  typedef enum logic {T_WAIT, T_ACK} tst_t;
  mst_t m_state; tst_t t_state;
  always_ff @(posedge clk)
    if (rst) begin m_state <= M_IDLE; done <= 1'b0; end
    else begin
      done <= 1'b0;
      case (m_state)
        M_IDLE: if (go) m_state <= M_REQ;
        M_REQ:  if (ack) m_state <= M_BUSY;
        M_BUSY: if (!ack) begin m_state <= M_IDLE; done <= 1'b1; end
        default: m_state <= M_IDLE;
      endcase
    end
  assign req = m_state == M_REQ;
  always_ff @(posedge clk)
    if (rst) begin t_state <= T_WAIT; w <= '0; end
    else case (t_state)
      T_WAIT: if (req) begin w <= w + 1'b1; if (w == 2'd2) t_state <= T_ACK; end
      T_ACK:  if (!req) begin t_state <= T_WAIT; w <= '0; end
    endcase
  assign ack = t_state == T_ACK;
endmodule
