# Điểm tin Legal Updates tối Chủ nhật

Bot gửi **một tin nhắn lúc 23h Chủ nhật theo giờ Việt Nam**. Kỳ báo cáo tính từ
23h Chủ nhật tuần trước đến ngay trước 23h Chủ nhật tuần này. Tin được xác nhận
lúc 23h hoặc muộn hơn thuộc kỳ sau. Kỳ đầu chỉ có các tin ghi nhận từ khi triển khai.

## Cài đặt

1. Triển khai cùng mã nguồn của PR #8. Dùng cùng thư mục, tài khoản và môi trường
   Python với tiến trình gửi cảnh báo. Giữ các lịch hiện có.
2. Mặc định chọn kênh chính. Có thể đặt `LEGAL_WEEKLY_CHANNEL=test` trong
   `.env` để thử trên kênh thử nghiệm, `main` để dùng kênh chính hoặc `off`
   để tắt. Đặt cùng giá trị cho tiến trình gửi tin gốc và tiến trình điểm tin.
   Bot chỉ ghi nhận các tin đã gửi thành công trên kênh được chọn.
3. Để có phần phân tích, bật cả `LEGAL_AI_ENABLED=1` và `LEGAL_AI_WHATSAPP=1`
   theo [hướng dẫn OpenAI](openai-review.md). Bot chỉ lưu lại phần tóm tắt và tác động
   đã dùng cho cảnh báo thành công. Không gọi thêm API. Bài cũ chưa lưu phần
   đánh giá công khai dùng mô tả gốc. Nội dung chỉ dành cho nội bộ không được đưa vào bản tin.
4. Xem trước nội dung tính đến thời điểm chạy, không gửi và không đánh dấu đã gửi.

   ```bash
   cd /workspace/Legal-Crawler
   .venv/bin/python weekly_digest.py --preview
   ```

5. Thêm duy nhất dòng có `weekly_digest.py --scheduled` trong
   [crontab_cmd.sh](../crontab_cmd.sh) vào crontab của tài khoản chạy bot.
   Kiểm tra bằng `crontab -l | grep weekly_digest.py`. Lịch kiểm tra mỗi 5 phút,
   mã Python chỉ cho phép gửi vào giờ 23 của Chủ nhật theo múi giờ
   `Asia/Ho_Chi_Minh`. Lần chạy đầu là 23h00, các lần sau kiểm tra trạng thái
   để tránh đăng lại. Máy chủ dùng giờ UTC vẫn giữ nguyên lịch.

## Nội dung

Mỗi bài thuộc một lĩnh vực, xếp theo tin mới nhất, đánh số lại từ 1 trong từng nhóm.
Ưu tiên từ khóa ở tiêu đề, tiếp đó là từ khóa trong tệp và mô tả. Hai đường dẫn
cùng mã văn bản hoặc chỉ khác tham số theo dõi được gộp theo quy tắc của crawler.

Bot chỉ nêu nhóm khách hàng có khả năng chịu tác động nếu có phân tích đã đối chiếu
trích dẫn, đúng bài và đúng kênh. Nếu thiếu kết quả, bot dùng mô tả gốc khi có
và ghi rõ phần chưa đánh giá. Khi không ghi nhận tin, bot vẫn gửi một dòng thông báo.

Mặc định dành 12.000 ký tự cho một tin nhắn. Có thể chỉnh bằng `LEGAL_WEEKLY_CHARS`
theo độ dài thực tế mà kênh nhận được. Nếu vượt mức, bot rút gọn nội dung trước,
sau đó chọn xen kẽ các lĩnh vực và báo số bài còn lại. Bot không cắt đường dẫn.

## Kiểm tra vận hành

Nhật ký ở `logs/weekly.log`. Lịch sử bài gốc nằm trong `.state/weekly.sqlite3`,
dữ liệu bài quá 30 ngày được dọn khi ghi tin mới. Giữ lại tệp này khi triển khai lại.
Bảng `editions` lưu trạng thái theo kênh và tuần.

- `sent` là đã được xác nhận.
- `pending` là chờ thử lại sau lỗi hết thời gian kết nối, HTTP 429 hoặc HTTP 422 với trạng thái STARTING, tối đa ba lần gửi trong khung giờ.
- `check` hoặc `sending` kéo dài sau khi tiến trình đã dừng cần kiểm tra trực tiếp trên kênh và đối chiếu nhật ký. Bot không tự phát lại khi chưa biết lần gửi trước có thành công không.
