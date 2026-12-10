//==============================================================================
// tb_bridge_scan.v
//
// ``run_bridge_scan``（read_line + bridge_scan）的逐拍向量仿真台。
//
//   +VECTORS=<path>  每拍一行（12 个十进制整数）：
//                      <global_rst> <read_rst> <read_req> <main_clk>
//                      <backup_clk> <ink_bit> <row_accept> <row_rescan>
//                      <row_start> <row_end> <row_index> <pad>
//                    第 i 行向量在第 i 个监测上升沿之前驱动，DUT 在该沿
//                    采样；#1 后（NBA 稳定）记录输出。
//   +TRACE=<path>    每拍一行（9 个整数）：
//                      <beat> <can_read> <bridge_row> <rows_accepted>
//                      <overflow> <sample_count> <shift_clk> <line_done>
//                      <last_ink_mask>
//   +SUMMARY=<path>  每个 row_end 拍一行（11 个整数）：
//                      <row_index> <can_read> <bridge_row> <rows_accepted>
//                      <overflow> <sample_count> <line_done>
//                      <last_ink_mask> <beat> <row_accept> <row_rescan>
//
// 测试台不生成任何时钟：所有激励均由向量文件逐拍给出，因此 RTL 与
// Python 参考模型在完全相同的输入逐拍对齐比较。
//==============================================================================

`timescale 1ns / 1ps

module tb_bridge_scan;

  reg         clk = 1'b0;
  reg         rst = 1'b0;
  reg         read_rst = 1'b0;
  reg         read_req = 1'b0;
  reg         main_clk = 1'b0;
  reg         backup_clk = 1'b0;
  reg         ink_bit = 1'b0;
  reg         row_accept = 1'b0;
  reg         row_rescan = 1'b0;

  wire        shift_clk;
  wire        line_done;
  wire        can_read;
  wire [6:0]  bridge_row;
  wire [6:0]  rows_accepted;
  wire [7:0]  last_ink_mask;
  wire [3:0]  sample_count;
  wire        overflow;

  always #5 clk = ~clk;

  run_bridge_scan #(.PIXELS(8), .STOP_BEATS(6), .HIGH_BEATS(2), .MAX_ROWS(64))
  dut (
    .clk          (clk),
    .rst          (rst),
    .read_rst     (read_rst),
    .read_req     (read_req),
    .main_clk     (main_clk),
    .backup_clk   (backup_clk),
    .ink_bit      (ink_bit),
    .row_accept   (row_accept),
    .row_rescan   (row_rescan),
    .shift_clk    (shift_clk),
    .line_done    (line_done),
    .can_read     (can_read),
    .bridge_row   (bridge_row),
    .rows_accepted(rows_accepted),
    .last_ink_mask(last_ink_mask),
    .sample_count (sample_count),
    .overflow     (overflow)
  );

  reg [1023:0] vectors_path = 1024'd0;
  reg [1023:0] trace_path   = 1024'd0;
  reg [1023:0] summary_path = 1024'd0;
  integer vfd = 0, tfd = 0, sfd = 0;

  integer beat = 0;
  integer code = 0;
  integer n_vectors = 0;

  integer v_g_rst = 0, v_r_rst = 0, v_req = 0, v_main = 0, v_bak = 0;
  integer v_ink = 0, v_acc = 0, v_rsc = 0, v_start = 0, v_end = 0;
  integer v_idx = 0, v_pad = 0;

  initial begin
    if (!$value$plusargs("VECTORS=%s", vectors_path)) begin
      $display("TB_ERROR: missing +VECTORS=<path>");
      $finish(2);
    end
    if (!$value$plusargs("TRACE=%s", trace_path)) begin
      $display("TB_ERROR: missing +TRACE=<path>");
      $finish(2);
    end
    if (!$value$plusargs("SUMMARY=%s", summary_path)) begin
      $display("TB_ERROR: missing +SUMMARY=<path>");
      $finish(2);
    end

    vfd = $fopen(vectors_path, "r");
    tfd = $fopen(trace_path, "w");
    sfd = $fopen(summary_path, "w");
    if (vfd == 0 || tfd == 0 || sfd == 0) begin
      $display("TB_ERROR: cannot open input/output file");
      $finish(2);
    end

    code = $fscanf(vfd, "%d %d %d %d %d %d %d %d %d %d %d %d",
                   v_g_rst, v_r_rst, v_req, v_main, v_bak, v_ink,
                   v_acc, v_rsc, v_start, v_end, v_idx, v_pad);
    while (code == 12) begin
      rst        = v_g_rst[0];
      read_rst   = v_r_rst[0];
      read_req   = v_req[0];
      main_clk   = v_main[0];
      backup_clk = v_bak[0];
      ink_bit    = v_ink[0];
      row_accept = v_acc[0];
      row_rescan = v_rsc[0];

      @(posedge clk);
      #1;

      $fwrite(tfd, "%0d %0d %0d %0d %0d %0d %0d %0d %0d\n",
              beat, can_read, bridge_row, rows_accepted, overflow,
              sample_count, shift_clk, line_done, last_ink_mask);
      if (v_end[0])
        $fwrite(sfd, "%0d %0d %0d %0d %0d %0d %0d %0d %0d %0d %0d\n",
                v_idx, can_read, bridge_row, rows_accepted, overflow,
                sample_count, line_done, last_ink_mask, beat,
                row_accept, row_rescan);

      beat = beat + 1;
      n_vectors = n_vectors + 1;
      code = $fscanf(vfd, "%d %d %d %d %d %d %d %d %d %d %d %d",
                     v_g_rst, v_r_rst, v_req, v_main, v_bak, v_ink,
                     v_acc, v_rsc, v_start, v_end, v_idx, v_pad);
    end

    if (code != -1 && code != 0) begin
      $display("TB_ERROR: malformed VECTORS line at beat %0d (code=%0d)",
               beat, code);
    end

    $fclose(vfd);
    $fclose(tfd);
    $fclose(sfd);
    #20;
    $display("TB_OK: beats=%0d bridge_row=%0d rows_accepted=%0d overflow=%0d",
             n_vectors, bridge_row, rows_accepted, overflow);
    $finish(0);
  end

endmodule
