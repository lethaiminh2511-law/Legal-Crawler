# Phân tích bằng OpenAI và gửi kết quả lên WhatsApp

Mặc định tắt. Sau khi triển khai, tin WhatsApp vẫn theo bộ lọc, lịch và nội dung cũ.
Khi bật, worker đọc tiêu đề và summary_raw của tin được định dạng, hoặc trích đoạn
quanh từ khóa trong tệp khớp đầu tiên mà document_watch đã đọc. Tối đa 16.000 byte
cho mỗi đầu vào. OCR có thể chỉ cung cấp một trang. Tin có trích đoạn dùng trích đoạn đó kèm tiêu đề.
Bot không đọc lại toàn bộ hồ sơ, không rà soát tin đã bị lọc, không đưa hồ sơ khách hàng lên WhatsApp. Chỉ bật trên nguồn công khai được phép xử lý qua OpenAI.

## Triển khai trên máy chủ

1. Kiểm tra Personal trong Billing → Credit grants tại
   https://platform.openai.com/settings/organization/billing/credit-grants .
   Xác minh số dư, kỳ hạn, trạng thái tự nạp và mọi khoản trả phí trước khi bật.
   Dùng project riêng được công ty cho phép trong đúng tổ chức. Tạo key giới hạn
   quyền ghi Responses và cấp cho worker qua tệp bí mật, chỉ tài khoản chạy cron
   được đọc (0600). Không gửi key trong chat, không lưu trong Git.
2. Triển khai nhánh đã duyệt vào /workspace/Legal-Crawler. Dùng môi trường Python
   hiện có với requests và python-dotenv. Chạy từ thư mục gốc trước khi bật.
   `python -m unittest discover -s tests`
3. Thêm các dòng sau vào cấu hình .env riêng của máy chủ, đổi đường dẫn thực tế.
   Ngày dừng là đầu ngày theo giờ Việt Nam. Ví dụ dưới dừng trước kỳ tiếp theo.

   ```dotenv
   LEGAL_AI_ENABLED=1
   LEGAL_AI_WHATSAPP=1
   LEGAL_AI_UNTIL=2027-01-17
   LEGAL_AI_KEY_FILE=/run/secrets/legal-crawler-openai
   ```

4. Dùng cùng user cho các cron. Chỉ bổ sung dòng legal_ai.py trong crontab_cmd.sh
   nếu chưa có, giữ nguyên các lịch khác. Worker chạy mỗi 5 phút, tối đa 4 yêu cầu
   mỗi lần và 20 lần thử/ngày cho mỗi DB, kể cả lỗi. Xem logs/legal-ai.log.
   HTTP 400/401/403/404/429 khóa các lượt còn lại trong ngày. Kiểm tra cấu hình,
   quyền và số dư trước khi chạy lại. Nếu chưa muốn gửi dữ liệu ra ngoài, giữ
   LEGAL_AI_ENABLED=0. Tắt bằng cùng biến này và dừng worker đang chạy nếu cần.
5. Đọc kết quả bằng lệnh bên dưới. Kiểm tra trích dẫn và phạm vi nguồn trước khi dùng.
   Dữ liệu tại ~/.legal-crawler-ai/review.db (thư mục 0700). Worker xóa bản ghi
   quá 30 ngày khi chạy. Khi ngừng triển khai cần quản lý tệp và bản sao lưu riêng.

## Khi không nhận được tin gốc trên WhatsApp

Trên máy chủ, dùng cùng tài khoản và cấu hình với cron. Lệnh này chỉ đọc trạng
thái phiên và quyền của từng kênh. Lệnh không đăng tin, gọi OpenAI hay sửa hàng đợi.

```bash
cd /workspace/Legal-Crawler
.venv/bin/python whatsapp_sender.py --check
```

- Phiên cần ở trạng thái `WORKING`. Nếu thấy `SCAN_QR_CODE`, liên kết lại thiết bị
  trong WAHA. Kiểm tra cả hai kênh `main` và `test` có quyền `OWNER` hoặc `ADMIN`.
- Với HTTP 401, kiểm tra khóa của tiến trình cron. Bot ưu tiên `WAHA_API_KEY`,
  sau đó là `WHATSAPP_API_KEY`, bỏ qua giá trị trống và bản băm `sha512:` của
  máy chủ. Giữ khóa gốc ngoài Git. Với HTTP 403, kiểm tra quyền gọi API và quyền
  đăng bài. Với HTTP 5xx, đối chiếu log WAHA cùng thời điểm.
- Nếu kiểm tra đạt nhưng vẫn gặp lỗi, xem mã HTTP của `/api/sendText` trong
  `logs/cron.log`. Kiểm tra quyền đọc không đảm bảo gửi được tin.

Mỗi cặp tin và kênh là một lượt gửi. `sent` đếm lượt WAHA nhận yêu cầu, `failed`
đếm lượt lỗi trong lần chạy này, `deferred` đếm lượt đang chờ đến hạn thử lại.
Nếu còn lỗi hoặc lượt phải chờ, `main.py` trả mã khác 0. Tin theo khung giờ được
lưu tại `.state/date_alerts.sqlite3` trước khi gửi. Giữ nguyên thư mục `.state`
khi cập nhật. Cron `date_watch.py` mỗi 5 phút sẽ thử lại những kênh chưa xác nhận.
Hồ sơ thẩm định vẫn dùng `moj_watch.py`. Nếu WAHA đã nhận tin nhưng mất phản hồi,
lần thử lại có thể gây trùng.

Với tin theo giờ bị lỗi **trước bản sửa**, kiểm tra lại tệp JSON và đối chiếu
trên cả hai kênh. Bản cũ có thể chưa lưu lịch sử. Chỉ khi còn đúng dữ liệu của
ngày hiện tại và đã xác minh cả khung trưa bị thiếu trên cả hai kênh mới dùng
`.venv/bin/python whatsapp_sender.py --window midday`. Lệnh này **gửi thật**,
có thể xử lý cả các lượt đang chờ đến hạn. Không chạy lại toàn bộ crawler để
khôi phục dữ liệu cũ vì các tệp JSON có thể bị ghi đè.

## Gửi phân tích lên WhatsApp

Đặt cả hai biến trên thành 1 ở tiến trình gửi tin và tiến trình phân tích.
Để chỉ phân tích nội bộ, bỏ LEGAL_AI_WHATSAPP hoặc đặt bằng 0.
Chạy lại tiến trình nếu biến môi trường đang được nạp cố định.

Bot gửi tin gốc ngay. Khi WhatsApp xác nhận thành công, bot ghi nhận kênh đó
để gửi một tin bổ sung sau khi phân tích có trích dẫn khớp với nguồn.
Tin bổ sung gồm tóm tắt, tối đa bốn tác động theo nhóm đối tượng, phạm vi đọc
và liên kết gốc. Chỉ báo cáo nội bộ có đối chiếu khách hàng. Trích dẫn khớp
không bảo đảm AI diễn giải đúng. Tin chưa hoàn thành hoặc cần kiểm tra thủ công
không có thông báo AI. Không tự gửi lại toàn bộ kết quả cũ khi bật tính năng.

Mỗi kênh thử gửi tối đa ba lần, cách nhau ít nhất năm phút, dùng lại kết quả đã lưu.
Nếu mất phản hồi sau khi WhatsApp đã nhận tin thì lần thử lại có thể gây trùng.
Khi bật lại, các tin đã xếp hàng trước khi tắt vẫn có thể được gửi trong thời hạn lưu.

## Đối chiếu khách hàng tại máy chủ

Tạo ~/.legal-crawler-ai/profiles.json (0600) bên ngoài repo. Dùng mã nội bộ, ví dụ

```json
{"KH01":["ad_provider","social_platform"],"KH02":["advertiser"],"KH03":["marketplace"]}
```

Danh mục vai trò nằm trong ROLES của legal_ai.py. Chỉ lệnh xuất báo cáo đọc hồ sơ.
Thay đổi hồ sơ có hiệu lực ngay khi xuất lại, không tốn thêm lượt gọi API.

```bash
umask 077
.venv/bin/python legal_ai.py --report --profiles "$HOME/.legal-crawler-ai/profiles.json" > "$HOME/.legal-crawler-ai/report.jsonl"
```

Có thể bỏ --profiles để chỉ đọc tóm tắt và vai trò. Mỗi dòng là một kết quả JSON.
ready nghĩa là trích dẫn có trong nguồn, vẫn cần luật sư kiểm tra cách diễn giải.
review cần đọc thủ công. pending đang chờ hoặc chờ thử lại. Không có vai trò khớp
chưa đủ để kết luận khách hàng không liên quan.

## Chi phí

Worker dùng gpt-5.4-mini qua Responses API với store=false và tối đa 2.000 token
đầu ra. Có thể phát sinh phí nếu tổ chức có thanh toán riêng và hết credits.
Giới hạn số lượt không phải giới hạn tiền. Không có API kiểm tra số dư trong worker.
Không bật nếu cần bảo đảm chi phí bằng 0 mà chưa xác minh được cấu hình thanh toán.
