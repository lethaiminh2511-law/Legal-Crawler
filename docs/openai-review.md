# Phân tích bằng OpenAI và gửi kết quả lên WhatsApp

Mặc định tắt. Sau khi triển khai, tin WhatsApp vẫn theo bộ lọc, lịch và nội dung cũ.
Khi bật, `main.py` xử lý hàng đợi sau khi gửi tin gốc. AI đọc tiêu đề và summary_raw của tin được định dạng, hoặc trích đoạn
quanh từ khóa trong tệp khớp đầu tiên mà document_watch đã đọc. Tối đa 16.000 byte
cho mỗi đầu vào. OCR có thể chỉ cung cấp một trang. Tin có trích đoạn dùng trích đoạn đó kèm tiêu đề.
Bot không đọc lại toàn bộ hồ sơ, không rà soát tin đã bị lọc, không đưa hồ sơ khách hàng lên WhatsApp. Chỉ bật trên nguồn công khai được phép xử lý qua OpenAI.

## Triển khai trên máy chủ

1. Kiểm tra Personal trong Billing → Credit grants tại
   https://platform.openai.com/settings/organization/billing/credit-grants .
   Xác minh số dư, kỳ hạn, trạng thái tự nạp và mọi khoản trả phí trước khi bật.
   Dùng project riêng được công ty cho phép trong đúng tổ chức. Tạo key giới hạn
   quyền ghi Responses và cấp cho bot qua tệp bí mật, chỉ tài khoản chạy cron
   được đọc (0600). Không gửi key trong chat, không lưu trong Git.
2. Triển khai nhánh đã duyệt vào /workspace/Legal-Crawler. Dùng môi trường Python
   hiện có với requests và python-dotenv. Chạy từ thư mục gốc trước khi bật.
   `python -m unittest discover -s tests`
3. Đặt các biến sau trên máy chủ. Thay đường dẫn bằng vị trí tệp khóa thực tế.
   Nếu dùng `.env`, giữ cấu hình riêng trên máy chủ, không đưa thay đổi này lên Git.

   ```dotenv
   LEGAL_AI_ENABLED=1
   LEGAL_AI_WHATSAPP=1
   LEGAL_AI_KEY_FILE=/run/secrets/legal-crawler-openai
   ```

   `LEGAL_AI_UNTIL` là tùy chọn. Bỏ biến này hoặc để trống để AI chạy không có
   ngày dừng (`until=none`). Hạn mức 20 lượt mỗi ngày vẫn áp dụng. Nếu muốn
   tự dừng, đặt ngày theo dạng `YYYY-MM-DD`. Ví dụ, `LEGAL_AI_UNTIL=2027-01-01`
   dừng AI từ 00:00 ngày 01/01/2027 theo giờ Việt Nam.

4. Kiểm tra cục bộ từ thư mục gốc bằng chính tài khoản chạy lịch.

   ```bash
   .venv/bin/python main.py --check-ai
   ```

   Lệnh chỉ kiểm tra cấu hình, ngày dừng nếu có, quyền và khả năng đọc tệp khóa. Lệnh
   không quét nguồn, không gọi API, không gửi tin và không sửa hàng đợi. Cần thấy
   `AI config OK: mode=WhatsApp` nếu muốn gửi phân tích lên kênh. Chế độ `private`
   chỉ lưu kết quả tại máy chủ. Lệnh này không kiểm tra số dư hay hiệu lực khóa.

5. Giữ lịch `main.py` hiện tại và các lịch quét nguồn. Không cần cron riêng cho
   `legal_ai.py`. Nếu đã cài dòng đó, bỏ riêng dòng đó khi chuyển sang lịch mới.
   Dùng cùng tài khoản và thư mục dữ liệu cho các lịch. Xem `logs/cron.log` nếu
   dùng lịch mẫu. Mỗi lần chạy `main.py` có thể dùng hết số lượt còn lại trong
   hạn mức 20 lượt/ngày cho mỗi cơ sở dữ liệu, tính cả lần thử lỗi. Lỗi HTTP
   400/401/403/404/429 của OpenAI khóa các lượt còn lại trong ngày.
6. Dòng `AI reviews` cho biết số kết quả hợp lệ mới (`ready`), lỗi phân tích
   (`errors`), số bài còn chờ (`pending`) và số tin phân tích đã gửi hoặc lỗi
   (`notices_sent`, `notices_failed`). Lỗi cấu hình AI, lỗi phân tích hay lỗi gửi
   phân tích trả mã khác 0. Lỗi gửi tin gốc vẫn được báo riêng. Nếu ngày dừng
   đã đến hoặc sai định dạng, bot vẫn gửi tin gốc và bỏ qua bước AI.
7. Dữ liệu nằm tại `~/.legal-crawler-ai/review.db` (thư mục 0700). Bot xóa bản
   ghi quá 30 ngày khi xử lý hàng đợi. Quản lý tệp và bản sao lưu riêng khi ngừng
   triển khai. Đặt `LEGAL_AI_ENABLED=0` để tắt AI trong các lần chạy tiếp theo.

## Khi không nhận được tin gốc trên WhatsApp

Trên máy chủ, dùng cùng tài khoản và cấu hình với cron. Lệnh này chỉ đọc trạng
thái phiên và quyền của từng kênh. Lệnh không đăng tin, gọi OpenAI hay sửa hàng đợi.

```bash
cd /workspace/Legal-Crawler
.venv/bin/python whatsapp_sender.py --check
```

- Phiên cần ở trạng thái `WORKING`. Nếu thấy `SCAN_QR_CODE`, liên kết lại thiết bị
  trong WAHA. Kiểm tra cả hai kênh `main` và `test` có quyền `OWNER` hoặc `ADMIN`.
- Khi WAHA trả `HTTP 422 session=STARTING`, bot kiểm tra trạng thái khoảng
  3 giây một lần trong tối đa 30 giây cho mỗi đợt gửi. Nếu phiên chuyển sang
  `WORKING`, bot kiểm tra lại hàng đợi rồi thử gửi lại một lần. Nếu phiên vẫn
  chưa sẵn sàng, các tin còn lại được giữ để thử sau. Bot không tự khởi động
  lại WAHA hoặc đăng xuất thiết bị. Nếu nhiều lần kiểm tra vẫn thấy `STARTING`,
  xem log dịch vụ WAHA trên máy chủ để tìm nguyên nhân.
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

Khi phiên đã sẵn sàng, có thể chạy lệnh sau để **gửi thật** các tin đang chờ
đã đến hạn trên cả hai kênh, kể cả tin từ các khung giờ trước.

```bash
.venv/bin/python main.py --retry-pending
```

Lệnh này bỏ qua quét nguồn và không gọi OpenAI. Bot dùng các hàng đợi đã lưu
và chỉ gửi bản phân tích có sẵn cho kênh đã nhận tin gốc. Nếu còn lượt chưa
đến hạn, đợi ít nhất 5 phút từ lần gửi lỗi rồi kiểm tra lại. Các bài chưa
phân tích sẽ chờ lần chạy `main.py` thông thường.

`ready=1` nghĩa là đã tạo một kết quả AI mới. `notices_sent=0` và
`notices_failed=0` có thể xảy ra khi chưa kênh nào nhận được tin gốc.
`notices_deferred` đếm các lượt gửi phân tích phải hoãn trong đợt này do WAHA
chưa sẵn sàng. Các lượt đó không trừ vào giới hạn ba lần gửi phân tích.

Với tin theo giờ bị lỗi **trước bản sửa**, kiểm tra lại tệp JSON và đối chiếu
trên cả hai kênh. Bản cũ có thể chưa lưu lịch sử. Chỉ khi còn đúng dữ liệu của
ngày hiện tại và đã xác minh cả khung trưa bị thiếu trên cả hai kênh mới dùng
`.venv/bin/python whatsapp_sender.py --window midday`. Lệnh này **gửi thật**,
có thể xử lý cả các lượt đang chờ đến hạn. Không chạy lại toàn bộ crawler để
khôi phục dữ liệu cũ vì các tệp JSON có thể bị ghi đè.

## Gửi phân tích lên WhatsApp

Đặt `LEGAL_AI_ENABLED=1` và `LEGAL_AI_WHATSAPP=1`.
Để chỉ phân tích nội bộ, bỏ LEGAL_AI_WHATSAPP hoặc đặt bằng 0.
Chạy lại tiến trình nếu biến môi trường đang được nạp cố định.

Bot gửi tin gốc ngay. Khi WhatsApp xác nhận thành công, bot ghi nhận kênh đó
để gửi một tin bổ sung sau khi phân tích có trích dẫn khớp với nguồn.
Tin bổ sung gồm tóm tắt, tối đa bốn tác động theo nhóm đối tượng, phạm vi đọc
và liên kết gốc. Chỉ báo cáo nội bộ có đối chiếu khách hàng. Trích dẫn khớp
không bảo đảm AI diễn giải đúng. Tin chưa hoàn thành hoặc cần kiểm tra thủ công
không có thông báo AI. Không tự gửi lại toàn bộ kết quả cũ khi bật tính năng.

Các lần quét nhanh MOJ, trang chỉ ghi ngày và tệp đính kèm vẫn gửi tin gốc theo
lịch riêng. Các bài đó được phân tích ở lần chạy `main.py` kế tiếp. Chạy riêng
`whatsapp_sender.py` chỉ gửi tin gốc và ghi hàng đợi. Bản phân tích được gửi riêng
cho từng kênh, tối đa ba lần thử. Nếu gửi lỗi, bot dùng lại kết quả đã lưu khi
`main.py` chạy tiếp sau ít nhất năm phút.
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

Bot dùng gpt-5.4-mini qua Responses API với store=false và tối đa 2.000 token
đầu ra. Có thể phát sinh phí nếu tổ chức có thanh toán riêng và hết credits.
Giới hạn số lượt không phải giới hạn tiền. Không có API kiểm tra số dư trong bot.
Không bật nếu cần bảo đảm chi phí bằng 0 mà chưa xác minh được cấu hình thanh toán.
