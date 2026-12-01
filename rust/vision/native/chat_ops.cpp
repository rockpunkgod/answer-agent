// Numeric OpenCV primitives used by the Rust chat parser. No OCR, window or I/O
// access.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <opencv2/imgproc.hpp>
#include <vector>

// Area resampling and squared-difference matching are also used by the
// forwarded-message detail window. Keep the pixel providers stateless.
extern "C" int aa_record_samples(const uint8_t *rgb, int width, int height,
                                 int out_width, uint8_t *result) noexcept {
  if (!rgb || !result || width <= 22 || height <= 0 || out_width <= 0)
    return -1;
  try {
    cv::Mat source(height, width, CV_8UC3, const_cast<uint8_t *>(rgb));
    cv::Mat output(height, out_width, CV_8UC3, result);
    cv::resize(source(cv::Rect(10, 0, width - 22, height)), output,
               output.size(), 0, 0, cv::INTER_AREA);
    return 0;
  } catch (...) {
    return -1;
  }
}
extern "C" int aa_record_scores(const uint8_t *a, const uint8_t *b, int width,
                                int height, int minimum,
                                float *scores) noexcept {
  if (!a || !b || !scores || width <= 0 || minimum <= 5 || minimum > height)
    return -1;
  try {
    cv::Mat old(height, width, CV_8UC3, const_cast<uint8_t *>(a));
    cv::Mat current(height, width, CV_8UC3, const_cast<uint8_t *>(b));
    cv::Mat output(height - minimum + 1, 1, CV_32FC1, scores);
    cv::matchTemplate(old.rowRange(5, height), current.rowRange(5, minimum),
                      output, cv::TM_SQDIFF);
    return 0;
  } catch (...) {
    return -1;
  }
}

struct ChatRect {
  int x, y, w, h, id, square;
  double area;
};

extern "C" int aa_chat_regions(const uint8_t *mask, int width, int height,
                               int operation, ChatRect *output, int capacity,
                               int *labels) noexcept {
  try {
    if (!mask || width <= 0 || height <= 0)
      return -1;
    cv::Mat input(height, width, CV_8UC1, const_cast<uint8_t *>(mask));
    if (operation == 0) {
      std::vector<std::vector<cv::Point>> contours;
      cv::findContours(input, contours, cv::RETR_EXTERNAL,
                       cv::CHAIN_APPROX_SIMPLE);
      const int n = static_cast<int>(contours.size());
      if (capacity < n)
        return n;
      for (int i = 0; i < n; ++i) {
        const auto &shape = contours[i];
        const auto box = cv::boundingRect(shape);
        std::vector<cv::Point> approx;
        cv::approxPolyDP(shape, approx, 1.0, true);
        bool square = approx.size() == 4;
        for (auto p :
             {box.tl(), cv::Point(box.x + box.width - 1, box.y),
              cv::Point(box.x, box.y + box.height - 1),
              cv::Point(box.x + box.width - 1, box.y + box.height - 1)}) {
          if (square)
            square =
                std::any_of(approx.begin(), approx.end(), [&](cv::Point q) {
                  return std::max(std::abs(q.x - p.x), std::abs(q.y - p.y)) <=
                         1;
                });
        }
        output[i] = {box.x,
                     box.y,
                     box.width,
                     box.height,
                     i,
                     int(square),
                     cv::contourArea(shape)};
      }
      return n;
    }
    cv::Mat filtered;
    if (operation == 2) {
      cv::erode(input, filtered, cv::Mat::ones(5, 5, CV_8UC1));
      cv::dilate(filtered, filtered, cv::Mat::ones(7, 7, CV_8UC1));
    } else if (operation == 3) {
      cv::morphologyEx(input, filtered, cv::MORPH_CLOSE, cv::Mat::ones(9,9,CV_8UC1));
    } else
      filtered = input;
    cv::Mat ids, stats, centroids;
    int count = cv::connectedComponentsWithStats(filtered, ids, stats,
                                                 centroids, 8, CV_32S) -
                1;
    if (capacity < count)
      return count;
    if (labels)
      ids.copyTo(cv::Mat(height, width, CV_32SC1, labels));
    for (int i = 0; i < count; ++i) {
      const auto s = stats.ptr<int>(i + 1);
      output[i] = {s[0], s[1], s[2], s[3], i + 1, 0, static_cast<double>(s[4])};
    }
    return count;
  } catch (const cv::Exception &) {
    return -1;
  } catch (...) {
    return -1;
  }
}
