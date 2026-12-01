#include <opencv2/imgproc.hpp>
#include <opencv2/photo.hpp>
#include <algorithm>
#include <cmath>

// Rust owns each buffer. Mat headers are borrowed only for this synchronous call.
extern "C" bool aa_resize_rgb(const unsigned char *source, int width, int height,
                              unsigned char *target, int dest_width, int dest_height) noexcept {
    try {
        cv::Mat from(height, width, CV_8UC3, const_cast<unsigned char *>(source));
        cv::Mat to(dest_height, dest_width, CV_8UC3, target);
        cv::resize(from, to, to.size(), 0, 0, cv::INTER_LINEAR);
        return true;
    } catch (...) { return false; }
}

struct Candidate { float xy[8]; float short_side; double score; };

extern "C" int aa_candidates(const float *score, int w, int h, float threshold,
                              Candidate *out, int capacity) noexcept {
    try {
        cv::Mat probabilities(h, w, CV_32F, const_cast<float *>(score));
        cv::Mat mask;
        cv::compare(probabilities, threshold, mask, cv::CMP_GT);
        cv::dilate(mask, mask, cv::Mat::ones(2,2,CV_8U));
        std::vector<std::vector<cv::Point>> contours;
        cv::findContours(mask, contours, cv::RETR_LIST, cv::CHAIN_APPROX_SIMPLE);
        int count = std::min(static_cast<int>(contours.size()), capacity);
        for (int i = 0; i < count; i++) {
            cv::RotatedRect rect = cv::minAreaRect(contours[i]);
            cv::Point2f points[4];
            rect.points(points);
            float min_x=points[0].x, max_x=min_x, min_y=points[0].y, max_y=min_y;
            for (int j = 0; j < 4; j++) {
                out[i].xy[j*2] = points[j].x;
                out[i].xy[j*2+1] = points[j].y;
                min_x=std::min(min_x,points[j].x); max_x=std::max(max_x,points[j].x);
                min_y=std::min(min_y,points[j].y); max_y=std::max(max_y,points[j].y);
            }
            out[i].short_side=std::min(rect.size.width,rect.size.height);
            int x0=std::max(0,std::min(w-1,static_cast<int>(std::floor(min_x))));
            int x1=std::max(0,std::min(w-1,static_cast<int>(std::ceil(max_x))));
            int y0=std::max(0,std::min(h-1,static_cast<int>(std::floor(min_y))));
            int y1=std::max(0,std::min(h-1,static_cast<int>(std::ceil(max_y))));
            cv::Rect roi(x0,y0,x1-x0+1,y1-y0+1);
            cv::Mat area = cv::Mat::zeros(roi.size(),CV_8U);
            std::vector<cv::Point> polygon;
            for (const auto& p: points) polygon.emplace_back(static_cast<int>(p.x-x0),static_cast<int>(p.y-y0));
            cv::fillPoly(area,std::vector<std::vector<cv::Point>>{polygon},1);
            out[i].score=cv::mean(probabilities(roi),area)[0];
        }
        return count;
    } catch (...) { return -1; }
}

extern "C" bool aa_min_rect(const int *xy, int length, float *box, float *short_side) noexcept {
    try {
        std::vector<cv::Point> path;
        for (int i=0;i<length;i++) path.emplace_back(xy[i*2],xy[i*2+1]);
        auto rect=cv::minAreaRect(path);
        cv::Point2f output[4];
        rect.points(output);
        for(int i=0;i<4;i++){box[i*2]=output[i].x; box[i*2+1]=output[i].y;}
        *short_side=std::min(rect.size.width,rect.size.height);
        return true;
    } catch(...) { return false; }
}

extern "C" bool aa_rectify(const unsigned char *src,int w,int h,const float *box,
                            unsigned char *target,int dw,int dh) noexcept {
    try{
        cv::Mat from(h,w,CV_8UC3,const_cast<unsigned char *>(src)), to(dh,dw,CV_8UC3,target);
        cv::Point2f corners[4];
        for(int i=0;i<4;i++) corners[i]={box[2*i],box[2*i+1]};
        float width=static_cast<float>(dw), height=static_cast<float>(dh);
        cv::Point2f dest[4]={{0,0},{width,0},{width,height},{0,height}};
        cv::warpPerspective(from,to,cv::getPerspectiveTransform(corners,dest),to.size(),
                            cv::INTER_CUBIC,cv::BORDER_REPLICATE);
        return true;
    } catch(...) {return false;}
}

extern "C" bool aa_morph(const uint8_t *src,int w,int h,uint8_t *dst,int kw,int kh,bool close) noexcept{
    try {
        cv::Mat input(h,w,CV_8U,const_cast<uint8_t*>(src)),output(h,w,CV_8U,dst);
        auto kernel=cv::Mat::ones(kh,kw,CV_8U);
        if(close) cv::morphologyEx(input,output,cv::MORPH_CLOSE,kernel);
        else cv::dilate(input,output,kernel);
        return true;
    }catch(...){return false;}
}

extern "C" int aa_components(const uint8_t *src,int w,int h,int* labels) noexcept{
    try{
        cv::Mat pixels(h,w,CV_8U,const_cast<uint8_t*>(src)),out(h,w,CV_32S,labels),stats,centers;
        return cv::connectedComponentsWithStats(pixels,out,stats,centers,8,CV_32S);
    }catch(...){return -1;}
}

extern "C" bool aa_smooth_paper(const uint8_t *src,int w,int h,uint8_t *small,int sw,int sh,
                                 uint8_t *large) noexcept{
    try{
        cv::Mat rgb(h,w,CV_8UC3,const_cast<uint8_t*>(src)),low,blurred(sh,sw,CV_8UC3,small);
        cv::resize(rgb,low,blurred.size(),0,0,cv::INTER_AREA);
        cv::medianBlur(low,blurred,9);
        cv::Mat out(h,w,CV_8UC3,large);
        cv::resize(blurred,out,out.size());
        return true;
    }catch(...){return false;}
}

extern "C" bool aa_inpaint(const uint8_t *src,const uint8_t *mask,int w,int h,uint8_t *dest) noexcept{
    try{
        cv::Mat img(h,w,CV_8UC3,const_cast<uint8_t*>(src)),ink(h,w,CV_8U,const_cast<uint8_t*>(mask)),out(h,w,CV_8UC3,dest);
        cv::inpaint(img,ink,out,5,cv::INPAINT_TELEA);return true;
    }catch(...){return false;}
}

extern "C" bool aa_object_shape(const int *xy,int length,float *values) noexcept{
    try{
        std::vector<cv::Point2f> points;
        for(int i=0;i<length;i++)points.emplace_back(static_cast<float>(xy[i*2]),static_cast<float>(xy[i*2+1]));
        auto r=cv::minAreaRect(points);
        values[0]=r.center.x;values[1]=r.center.y;values[2]=r.size.width;values[3]=r.size.height;values[4]=r.angle;
        return true;
    }catch(...){return false;}
}

extern "C" bool aa_otsu_rgb(const uint8_t *src,int w,int h,uint8_t *dest) noexcept{
    try{
        cv::Mat rgb(h,w,CV_8UC3,const_cast<uint8_t*>(src)),gray,out(h,w,CV_8U,dest);
        cv::cvtColor(rgb,gray,cv::COLOR_RGB2GRAY);cv::threshold(gray,out,0,255,cv::THRESH_BINARY_INV|cv::THRESH_OTSU);
        return true;
    }catch(...){return false;}
}

extern "C" bool aa_match_gray(const uint8_t* image,int w,int h,const uint8_t* pattern,
                               int pw,int ph,int* position,float* score) noexcept{
    try{
        const cv::Mat plane(h,w,CV_8U,const_cast<uint8_t*>(image));
        const cv::Mat tile(ph,pw,CV_8U,const_cast<uint8_t*>(pattern));
        cv::Mat values;
        cv::matchTemplate(plane,tile,values,cv::TM_CCOEFF_NORMED);
        double best;
        cv::Point p;
        cv::minMaxLoc(values,nullptr,&best,nullptr,&p);
        position[0]=p.x;position[1]=p.y;*score=static_cast<float>(best);
        return true;
    }catch(...){return false;}
}

