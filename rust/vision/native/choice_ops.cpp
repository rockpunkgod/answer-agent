// Stateless OpenCV operations for printed rules and route diagrams. No I/O or OCR.
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <limits>
#include <map>
#include <set>
#include <vector>
#include <opencv2/imgproc.hpp>

// The isolated correction must have two vertically aligned bowls on the same
// contour at adjacent thresholds, including when the page reader confuses B/D.
extern "C" int aa_written_b(const uint8_t* gray, int width, int height) {
    try {
        cv::Mat image(height, width, CV_8U, const_cast<uint8_t*>(gray));
        cv::Rect previous;
        for (int threshold : {120, 150, 180}) {
            std::vector<std::vector<cv::Point>> contours;
            std::vector<cv::Vec4i> hierarchy;
            cv::findContours(image < threshold, contours, hierarchy, cv::RETR_CCOMP, cv::CHAIN_APPROX_SIMPLE);
            std::map<int, std::vector<cv::Rect>> holes;
            std::vector<int> parents;
            for (size_t i=0; i<contours.size(); ++i) {
                int parent=hierarchy[i][3];
                if (parent<0 || cv::contourArea(contours[i])<5) continue;
                if (holes[parent].empty()) parents.push_back(parent);
                holes[parent].push_back(cv::boundingRect(contours[i]));
            }
            cv::Rect found;
            for (int parent : parents) {
                auto &children=holes[parent];
                if (children.size()!=2) continue;
                auto a=children[0], b=children[1];
                if (a.y>b.y) std::swap(a,b);
                const auto box=cv::boundingRect(contours[parent]);
                const auto overlap=std::min(a.x+a.width,b.x+b.width)-std::max(a.x,b.x);
                if (a.y+a.height>b.y+1 || overlap<0.25*std::min(a.width,b.width)) continue;
                if (std::min(a.height,b.height)<0.1*box.height || box.height<0.9*box.width) continue;
                found=box;
                if (!previous.empty() && std::abs(box.x-previous.x)+std::abs(box.y-previous.y)<=std::max(4.,.2*box.height)) return 1;
            }
            previous=found;
        }
        return 0;
    } catch (...) { return -1; }
}

extern "C" int aa_crossing(const uint8_t* pixels, int w, int h, int line_height, int* point) {
    try {
        cv::Mat mask(h,w,CV_8U,const_cast<uint8_t*>(pixels));
        const int scale=std::max(18,static_cast<int>(line_height*.7));
        std::vector<cv::Vec4i> lines, positive, negative;
        cv::HoughLinesP(mask,lines,1,CV_PI/180.,std::max(13,scale/2),scale,std::max(3,static_cast<int>(line_height*.15)));
        for (auto l : lines) {
            int dx=l[2]-l[0], dy=l[3]-l[1];
            if (!dx) continue;
            double slope=double(dy)/dx;
            if (std::abs(slope)<.45 || std::abs(slope)>6.) continue;
            (slope>0?positive:negative).emplace_back(l[0],l[1],dx,dy);
        }
        for (auto a:positive) for (auto b:negative) {
            double det=a[2]*b[3]-a[3]*b[2];
            double along=((b[0]-a[0])*b[3]-(b[1]-a[1])*b[2])/det;
            double across=((b[0]-a[0])*a[3]-(b[1]-a[1])*a[2])/det;
            if (along<=.18 || along>=.82 || across<=.18 || across>=.82) continue;
            int x=static_cast<int>(std::nearbyint(a[0]+along*a[2])), y=static_cast<int>(std::nearbyint(a[1]+along*a[3]));
            cv::Rect roi=cv::Rect(x-2,y-2,5,5)&cv::Rect(0,0,w,h);
            if (!roi.empty() && cv::countNonZero(mask(roi))) { point[0]=x;point[1]=y;return 1; }
        }
        return 0;
    } catch (...) {return -1;}
}

// Determine whether an OCR rectangle's center lies strictly inside a pen loop
// that encloses no other printed row.
extern "C" int aa_circled_rows(const uint8_t* mask, int width, int height, const int* boxes, int count, const uint8_t* wanted, uint8_t* result) {
    try {
        std::vector<std::vector<cv::Point>> contours;
        std::vector<cv::Vec4i> tree;
        cv::findContours(cv::Mat(height,width,CV_8U,const_cast<uint8_t*>(mask)),contours,tree,cv::RETR_CCOMP,cv::CHAIN_APPROX_SIMPLE);
        for (int i=0;i<count;i++) {
            if (!wanted[i]) continue;
            const int* b=boxes+4*i;
            cv::Point2f p((b[0]+b[2])*.5f,(b[1]+b[3])*.5f);
            for (size_t j=0;j<contours.size();j++) {
                if (tree[j][3]<0 || cv::pointPolygonTest(contours[j],p,false)<=0.) continue;
                bool other=false;
                for (int k=0;k<count;k++) {
                    const int* a=boxes+4*k;
                    if (!std::equal(a,a+4,b) && cv::pointPolygonTest(contours[j],cv::Point2f((a[0]+a[2])*.5f,(a[1]+a[3])*.5f),false)>=0.) {other=true;break;}
                }
                if (!other) {result[i]=1;break;}
            }
        }
        return 1;
    } catch (...) {return 0;}
}

namespace {
using Contours = std::vector<std::vector<cv::Point>>;
using Bounds = std::array<int,4>;
cv::Mat grayscale(const uint8_t* rgb, int w, int h) {
    cv::Mat result(h, w, CV_8U);
    for (int y=0; y<h; ++y) for (int x=0; x<w; ++x) {
        const auto p=rgb+(static_cast<size_t>(y)*w+x)*3;
        result.at<uint8_t>(y,x)=static_cast<uint8_t>((19595*p[0]+38470*p[1]+7471*p[2]+32768)>>16);
    }
    return result;
}
bool station(const int *b,const Contours& cs,int radius,const cv::Mat &centers,cv::Point &out) {
    std::vector<cv::Point2d> dots;
    const int height=b[3]-b[1];
    for(const auto& c:cs) {
        const auto r=cv::boundingRect(c);
        double cx=r.x+r.width/2.,cy=r.y+r.height/2.;
        const int a=std::min(r.width,r.height),z=std::max(r.width,r.height);
        if(z<=height&&a>=1.5*radius&&a/double(z)>.68&&b[1]<=cy&&cy<=b[3]&&
           std::min(std::abs(cx-b[0]),std::abs(cx-b[2]))<2*height&&!(b[0]<=cx&&cx<=b[2])) dots.emplace_back(cx,cy);
    }
    if(dots.empty()) {
        double margin=height/6.;
        for(int i=1;i<centers.rows;++i) {
            auto p=centers.ptr<double>(i); double x=p[0],y=p[1];
            if(b[1]<=y&&y<=b[3]&&std::min(std::abs(x-b[0]),std::abs(x-b[2]))<2*height&&
               !(b[0]+margin<x&&x<b[2]-margin)) dots.emplace_back(x,y);
        }
    }
    if(dots.size()!=1) return false;
    out=cv::Point(static_cast<int>(std::nearbyint(dots[0].x)),static_cast<int>(std::nearbyint(dots[0].y)));
    return true;
}
int arrows(cv::Point origin,const int* rows,int count,const cv::Mat& mask,const Contours& contours) {
    cv::Mat strong;cv::dilate(mask,strong,cv::Mat::ones(3,3,CV_8U));
    double short_edge=std::min(mask.rows,mask.cols);
    std::pair<double,int> sides[2]={{INFINITY,0},{INFINITY,0}};
    for(const auto& c:contours) {
        auto r=cv::boundingRect(c);double ax=r.x+r.width/2.,ay=r.y+r.height/2.;
        if(!(short_edge*.025<std::min(r.width,r.height)&&std::max(r.width,r.height)<short_edge*.115&&
             std::abs(ax-origin.x)<.31*mask.cols&&std::abs(ay-origin.y)<.26*mask.rows)) continue;
        bool name=false;
        for(int i=0;i<count;++i){auto b=rows+4*i;if(b[0]<=ax&&ax<=b[2]&&b[1]<=ay&&ay<=b[3]){name=true;break;}}
        if(name) continue;
        std::vector<cv::Point> hull;cv::convexHull(c,hull);
        double per=cv::arcLength(hull,true);std::set<int> votes;
        for(int i=0;i<2;++i) {
            const cv::Mat& pix=i?strong:mask;
            std::vector<cv::Point> tr;cv::approxPolyDP(hull,tr,per*(i?.08:.095),true);
            if(tr.size()!=3)continue;
            std::array<std::pair<double,int>,3> supp;
            for(int j=0;j<3;++j){
                cv::Point2d a=tr[(j+1)%3],b=tr[(j+2)%3],start=a*.23+b*.77,end=a*.77+b*.23;
                double sum=0;
                for(int k=0;k<=10;++k){
                    const cv::Point2d p=k==10?end:start+(end-start)*(k/10.);
                    sum+=pix.at<uint8_t>(static_cast<int>(std::nearbyint(p.y)),static_cast<int>(std::nearbyint(p.x)));
                }
                supp[j]={sum/11.,j};
            }
            std::sort(supp.begin(),supp.end());if(supp[0].first>.25||supp[1].first<.65)continue;
            int j=supp[0].second;
            double dx=tr[j].x-(tr[(j+1)%3].x+tr[(j+2)%3].x)/2.;
            if(std::abs(dx)>r.width*.24) votes.insert(dx>0?1:-1);
        }
        if(votes.size()==1){int i=ax<origin.x?0:1;double dx=ax-origin.x,dy=ay-origin.y;
            // Python's tuple minimum orders 右 before 左 on equal distances.
            std::pair<double,int> candidate{dx*dx+dy*dy,*votes.begin()};
            if(candidate.first<sides[i].first||(candidate.first==sides[i].first&&candidate.second>sides[i].second))sides[i]=candidate;
        }
    }
    return sides[0].second==sides[1].second?sides[0].second:0;
}
}
extern "C" int aa_choice_rules(const uint8_t* rgb,int w,int h,int* output,int cap) noexcept {
    if(!rgb||w<=0||h<=0||cap<0)return -1;
    try {
        cv::Mat gray=grayscale(rgb,w,h),mask,lines,labels,stats,centers;
        cv::compare(gray,150,mask,cv::CMP_LT);
        cv::morphologyEx(mask,lines,cv::MORPH_OPEN,cv::Mat::ones(1,std::max(14,w/50),CV_8U));
        int count=cv::connectedComponentsWithStats(lines,labels,stats,centers);
        int found=0;
        for(int i=1;i<count;++i){
            const int* s=stats.ptr<int>(i);
            if(s[2]<w*.018||s[2]>w*.16||s[3]>std::max(3,h/400))continue;
            if(found<cap)std::copy(s,s+4,output+4*found);
            ++found;
        }
        return found;
    }catch(...){return -1;}
}
extern "C" int aa_choice_route(const uint8_t* rgb,int w,int h,const int* boxes,int count,
    int origin_row,const int* stations,int n,int* visits,int* direction) noexcept {
    if(!rgb||!boxes||!direction||origin_row<0||origin_row>=count||w<=0||h<=0)return 0;
    try {
        auto gray=grayscale(rgb,w,h);
        const int r=std::max(2,static_cast<int>(std::nearbyint(std::min(w,h)/130.)));
        cv::Mat mask,thickness,labels,stats,centers;
        cv::threshold(gray,mask,144,1,cv::THRESH_BINARY_INV);
        cv::morphologyEx(mask,mask,cv::MORPH_OPEN,cv::getStructuringElement(cv::MORPH_ELLIPSE,{r,r}));
        Contours contours;cv::findContours(mask,contours,cv::RETR_EXTERNAL,cv::CHAIN_APPROX_SIMPLE);
        cv::distanceTransform(mask,thickness,cv::DIST_L2,5);
        cv::Mat cores;cv::compare(thickness,std::max(2.5,double(r)),cores,cv::CMP_GE);
        cv::connectedComponentsWithStats(cores,labels,stats,centers);
        cv::Point origin;
        if(!station(boxes+origin_row*4,contours,r,centers,origin))return 0;
        const int* b=boxes+origin_row*4;
        const int ring=std::max(5,static_cast<int>(std::nearbyint((b[3]-b[1])*.85)));
        std::vector<cv::Point> dots(n,{-1,-1});
        for(int i=0;i<n;++i){cv::Point p;if(stations[i]>=0&&stations[i]<count&&station(boxes+4*stations[i],contours,r,centers,p)&&p!=origin)dots[i]=p;}
        int topology=0,side=0;
        for(int threshold:{155,185}) {
            cv::Mat ink;cv::compare(gray,threshold,ink,cv::CMP_LT);cv::connectedComponents(ink,labels);
            const int start=labels.at<int>(origin);
            if(!start)return 0;
            for(int i=0;i<n;++i){int val=dots[i].x<0?-1:int(labels.at<int>(dots[i])==start);
                if(threshold==185&&visits[i]!=val)return 0;visits[i]=val;}
            cv::Mat cut;cv::compare(labels,start,cut,cv::CMP_EQ);
            const int d=static_cast<int>(std::ceil(ring*1.3));
            cv::Rect region(std::max(0,origin.x-d),std::max(0,origin.y-d),0,0);
            region.width=std::min(w,origin.x+d+1)-region.x;region.height=std::min(h,origin.y+d+1)-region.y;
            for(int y=region.y;y<region.br().y;++y)for(int x=region.x;x<region.br().x;++x){
                int dx=x-origin.x,dy=y-origin.y;if(dx*dx+dy*dy<ring*ring)cut.at<uint8_t>(y,x)=0;
            }
            cv::Mat branch;cv::connectedComponents(cut,branch);
            std::set<int> l,rr;
            for(int y=region.y;y<region.br().y;++y)for(int x=region.x;x<region.br().x;++x){
                int dx=x-origin.x,dy=y-origin.y,dist=dx*dx+dy*dy;
                int key=branch.at<int>(y,x);
                if(!key||dist<(ring+1)*(ring+1)||dist>ring*1.3*(ring*1.3))continue;
                if(dx<-.4*ring)l.insert(key);if(dx>.4*ring)rr.insert(key);
            }
            int shape=0,dir=0;
            if(l==rr&&l.size()==1){shape=1;}
            else if((l.empty()&&rr.size()==1)||(rr.empty()&&l.size()==1)){shape=2;dir=l.empty()?1:-1;}
            else return 0;
            if(threshold==185&&(shape!=topology||dir!=side))return 0;
            topology=shape;side=dir;
        }
        *direction=topology==1?arrows(origin,boxes,count,mask,contours):side;
        return topology;
    }catch(...){return 0;}
}

