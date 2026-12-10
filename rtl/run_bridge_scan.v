//==============================================================================
// run_bridge_scan.v
//
// 把 ``read_line.v`` 与 ``bridge_scan.v`` 串起来的联合顶层（同样可综合）：
//
//   * ``read_line`` 按提交的主/备钟与读行脉冲产生实际移位时钟与行完成；
//     ``read_rst`` 在每次读行前复位读行模块，使行 FSM 回到 IDLE；整片复位
//     ``rst`` 同时复位读行模块与桥连模块；
//   * ``bridge_scan`` 观察该移位时钟，在每个实际上升沿采八列墨迹；
//   * 行标记 ``row_accept`` / ``row_rescan`` 贯穿整次读行，由 bridge_scan 在
//     line_done 拍采样；
//   * ``bridge_row`` 保持首次桥连行号；``can_read`` 供机台判断何时可送下一行。
//
// 顶层不额外引入寄存器，便于综合与时序分析。
//==============================================================================

`timescale 1ns / 1ps

module run_bridge_scan #(
  parameter integer PIXELS     = 8,
  parameter integer STOP_BEATS = 6,
  parameter integer HIGH_BEATS = 2,
  parameter integer MAX_ROWS   = 64
) (
  input  wire clk,
  input  wire rst,          // 整片复位：只清 bridge_scan 的行摘要与桥连行号
  input  wire read_rst,     // 每次读行前的读行模块复位
  input  wire read_req,
  input  wire main_clk,
  input  wire backup_clk,
  input  wire ink_bit,
  input  wire row_accept,
  input  wire row_rescan,
  output wire shift_clk,
  output wire line_done,
  output wire can_read,
  output wire [6:0] bridge_row,
  output wire [6:0] rows_accepted,
  output wire [7:0] last_ink_mask,
  output wire [3:0] sample_count,
  output wire overflow
);

  read_line #(
    .PIXELS(PIXELS),
    .STOP_BEATS(STOP_BEATS),
    .HIGH_BEATS(HIGH_BEATS)
  ) u_read_line (
    .clk       (clk),
    .rst       (rst | read_rst),
    .read_req  (read_req),
    .main_clk  (main_clk),
    .backup_clk(backup_clk),
    .shift_clk (shift_clk),
    .line_done (line_done)
  );

  bridge_scan #(
    .COLS(PIXELS),
    .MAX_ROWS(MAX_ROWS)
  ) u_bridge_scan (
    .clk          (clk),
    .rst          (rst),
    .read_req     (read_req),
    .shift_clk    (shift_clk),
    .line_done    (line_done),
    .ink_bit      (ink_bit),
    .row_accept   (row_accept),
    .row_rescan   (row_rescan),
    .can_read     (can_read),
    .bridge_row   (bridge_row),
    .rows_accepted(rows_accepted),
    .last_ink_mask(last_ink_mask),
    .sample_count (sample_count),
    .overflow     (overflow)
  );

endmodule
