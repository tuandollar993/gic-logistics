# Kiểm thử bot biên lai trên Render Oregon

Service `gido-gemini-oregon-probe` chạy từ nhánh `codex/gemini-oregon-probe`, với Root Directory `ops/gemini-probe`. Cấu hình khởi động là `python server.py`. Service thử không chạy ứng dụng GIC chính, không kết nối Google Sheets hoặc cơ sở dữ liệu production.

Trong Environment của **service thử**, giữ `GEMINI_API_KEY` và cấu hình thêm hai biến sau:

- `GIDO_TEST_TELEGRAM_BOT_TOKEN`: token của bot thử riêng `@gidobaocao_bot`. Ứng dụng xác minh username và dừng nếu bot đã có webhook trỏ đến URL khác.
- `GIDO_TEST_TELEGRAM_CHAT_ID`: ID cuộc trò chuyện riêng với bot thử. Ảnh từ nhóm và từ tài khoản khác bị bỏ qua.

Khi có đủ biến, service dùng `getMe` xác minh danh tính trước khi đăng ký webhook `/telegram-test-webhook`. Không đưa token hoặc key vào mã nguồn, log hay tin nhắn. Khi chưa có token thử, service chỉ chạy kiểm tra Gemini bằng ảnh màu đỏ tự tạo.

Sau khi log có `GIDO_TELEGRAM_TEST active=1`, gửi biên lai mẫu JPEG, PNG hoặc WebP dưới 5 MB qua chat riêng. Đối chiếu ngày, chiều giao dịch, số tiền, người nhận và nội dung chuyển khoản rồi bấm **Xác nhận ghi sổ thử**. Nếu ảnh thiếu người nhận hoặc nội dung, bản xem trước hiện **Không đọc được** ở trường tương ứng. Khi ghi thành công, bot cập nhật tin nhắn thành **Đã ghi sổ thử**. Gửi lại cùng tệp để kiểm tra không phát sinh bản ghi thứ hai.

Sổ thử dùng SQLite tạm thời trên instance Render và có thể mất dữ liệu khi instance khởi động lại. Nút xác nhận hết hạn nếu bản ghi tương ứng không còn. Gửi lại ảnh để tạo nút mới. Cơ chế chống trùng áp dụng cho ảnh có nội dung byte giống nhau trong vòng đời sổ thử.

Kiểm tra cục bộ từ thư mục gốc:

```sh
python -m unittest discover -s ops/gemini-probe -p test_sandbox.py -v
```
