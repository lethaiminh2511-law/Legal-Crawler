# Kiểm tra Legal Crawler trước khi cập nhật server

Bản kiểm tra độc lập dựa trên PR #8 tại `8fae7d1`. Không cần dừng bot, chuyển nhánh
trong thư mục đang chạy, xóa lịch sử hay gửi tin để chạy kiểm thử. Dùng một bản
mã nguồn riêng và môi trường Python đã cài các thư viện của dự án.

## Chạy sau mỗi lần sửa mã nguồn

```bash
.venv/bin/python verify_crawler.py
```

Lệnh tạo bản sao tạm thời của mã Python và lịch mẫu, bỏ qua `.env`, các tệp tin
đã quét và `.state`. Bộ kiểm thử dùng dữ liệu mẫu, chặn kết nối mạng của Python
và kiểm tra cả tiến trình con. Nếu có bài lỗi, bị bỏ qua hoặc không tìm thấy bài
kiểm thử, lệnh kết thúc với mã khác 0. Đọc phần cuối kết quả để biết tên bài lỗi.

Các tình huống cần giữ khi thêm tính năng gồm

- Nguồn quét gặp lỗi kết nối, tiến trình bị lỗi, tệp hỏng hoặc thiếu đầu ra.
  Giữ tin hợp lệ của nguồn khác. Không báo trống khi chưa đủ dữ liệu.
- Tin lúc 09h59, 14h59, 16h59 và 21h59. Chế độ tự động quét chồng 5 phút.
  Lịch sử theo kênh ngăn gửi lại các bài đã xác nhận. Chế độ chọn khung giờ
  thủ công vẫn dùng đúng các mốc giờ cũ.
- WhatsApp báo 422 với phiên STARTING, chuyển sang WORKING, tiếp tục lỗi, cần quét QR,
  một kênh thành công và một kênh lỗi. Chạy lại sau khi khởi động lại.
- Hồ sơ thẩm định đã xếp hàng nhưng biến mất khỏi danh sách. Vẫn xử lý lại
  kênh đang chờ. Khi quét thành công và không có tin, chỉ báo một lần ở kênh thử.
- AI bật, tắt, thiếu cấu hình hoặc hết hạn mức. Kiểm tra kết quả đã lưu,
  tóm tắt gốc dự phòng và chống gửi lặp. Không gọi dịch vụ OpenAI thật.

## Kiểm tra thêm trên máy chạy bot

Dùng cùng tài khoản và cấu hình như cron. Cờ bên dưới chạy lại các kiểm thử
ngoại tuyến rồi kiểm tra công cụ đọc tài liệu, trạng thái WAHA trên localhost,
quyền trên hai kênh và cấu hình AI nếu được bật. Lệnh không gửi tin, không
gọi OpenAI và không xử lý hàng chờ.

```bash
.venv/bin/python verify_crawler.py --server
```

Nếu máy chủ chưa có bản kiểm tra này, các lệnh sau đã có trên PR #8 tại
`8fae7d1`. Chỉ chạy lệnh thứ ba khi cấu hình AI được bật.

```bash
.venv/bin/python whatsapp_sender.py --check
.venv/bin/python document_watch.py --check
.venv/bin/python main.py --check-ai
```

- WAHA cần báo `WORKING`, mỗi kênh cần quyền `OWNER` hoặc `ADMIN`. Nếu còn
  `STARTING`, kiểm tra phiên WAHA. Không khởi động lại hàng loạt hoặc chạy
  `main.py` để thử vì có thể phát tin thật.
- Kiểm tra công cụ PDF, Word, nén và OCR tiếng Việt, tiếng Anh. Nếu thiếu
  công cụ, chức năng đọc định dạng tương ứng cần được kiểm tra trên server.
- Đối chiếu `crontab -l` với `crontab_cmd.sh`. Bốn lượt quét chính của lịch mẫu
  chạy 09h55, 14h55, 16h55, 21h55 nếu cron dùng giờ Việt Nam. Kiểm tra múi giờ
  cron trước khi áp dụng. Các lệnh trên không thay đổi lịch hay kiểm tra lịch đang chạy.
- Kiểm tra quyền đọc chưa bảo đảm khả năng đăng bài. Kiểm thử ngoại tuyến cũng
  chưa xác nhận cấu trúc hiện tại của từng website.

## Cách đọc kết quả một lượt quét

| Mã thoát của lượt quét | Ý nghĩa |
| --- | --- |
| 0 | Không ghi nhận lỗi trong lượt chạy |
| 1 | Kiểm tra lỗi gửi, hàng chờ hoặc cấu hình trong nhật ký |
| 3 | Tin đã xử lý, có lỗi AI hoặc hết hạn mức |
| 4 | Nguồn quét hoặc tệp dữ liệu không đầy đủ, không báo trống |

Theo dõi `logs/cron.log` và đối chiếu `sent`, `failed`, `deferred` sau lượt chạy
thật. Khi WAHA đã nhận yêu cầu nhưng trả lời quá chậm, tin thường vẫn có thể
bị gửi lặp do chưa nhận được xác nhận. Kiểm tra kênh trước khi can thiệp vào
hàng chờ. Không xóa `.state` khi cập nhật.

Các tệp đầu vào chuẩn là `*_articles.json` và `moj_appraisals.json`. Nếu có
nguồn tự viết với tên khác, đối chiếu tên đầu ra trước khi dùng bản này.

## Kiểm tra điểm tin Chủ nhật

Bản này đã tích hợp chức năng điểm tin của PR #9 tại `7076a6c` với luồng gửi
của PR #8. Không chép đè bộ gửi hoặc lịch cũ của PR #9 lên bản này.

Bộ kiểm thử dựng lại các mốc 22h59, 23h00, 23h05 và 00h00 theo giờ Việt Nam.
Chỉ ghi nhận bài gửi thành công trên kênh được chọn. Điểm tin dùng phần tóm tắt
và tác động đã công khai, không tạo thêm lượt phân tích. Nếu WhatsApp trả
`422 STARTING`, lịch kiểm tra lại sau 5 phút, tối đa 3 lần gửi trong khung giờ.
Nếu mất phản hồi sau khi đã gửi yêu cầu, kiểm tra trạng thái `check` trước khi
thao tác. Xem [hướng dẫn điểm tin](weekly-digest.md) về lịch và thời điểm bắt đầu ghi nhận.
