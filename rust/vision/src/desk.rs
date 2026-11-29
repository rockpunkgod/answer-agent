use crate::{detector::PageOcr,ink::{BoxRect,Ink,components,hysteresis,paper_estimate,red_marks},photos::PhotoResult};
use image::{GrayImage,RgbImage,Rgb,imageops};

unsafe extern "C"{
    fn aa_object_shape(points:*const i32,len:i32,out:*mut f32)->bool;
    fn aa_otsu_rgb(src:*const u8,w:i32,h:i32,out:*mut u8)->bool;
}

pub struct Evidence {pub excluded:Vec<BoxRect>,pub observations:Vec<(BoxRect,String,String)>,pub boxes:Vec<BoxRect>}

pub fn barrel(mask:&GrayImage,boxes:&[BoxRect])->PhotoResult<bool>{
    if boxes.len()!=2{return Ok(false);}
    let mut shapes=Vec::new();
    for &[x,y,r,b] in boxes{
        let mut points=Vec::new();
        for yy in y..b{for xx in x..r{if mask.get_pixel(xx as u32,yy as u32)[0]!=0{points.push([xx,yy]);}}}
        if points.is_empty(){return Ok(false);}
        let mut v=[0.0;5];
        // SAFETY: input contains len x/y pairs, output has exactly five floats.
        if !unsafe{aa_object_shape(points.as_ptr().cast(),points.len().try_into()?,v.as_mut_ptr())}{return Err("pen geometry failed".into());}
        let[x,y,w,h,a]=v.map(f64::from);shapes.push((w.max(h),w.min(h),x,y,if w>=h{a}else{a+90.0},points.len()));
    }
    shapes.sort_by(|a,b|b.0.total_cmp(&a.0));let(len,width,x,y,angle,area)=shapes[0];let(tip,_,xx,yy,_,_)=shapes[1];
    if width<=0.0 || len<6.0*width || len<f64::from(mask.width().min(mask.height()))/10.0 || (area as f64)<0.5*len*width || tip>2.0*width{return Ok(false);}
    let(s,c)=angle.to_radians().sin_cos();let a=((xx-x)*c+(yy-y)*s).abs();
    Ok(len/2.0<a && a<2.0*len && (-(xx-x)*s+(yy-y)*c).abs()<=width)
}

fn exterior(paper:&RgbImage,boxes:&[BoxRect],w:u32,h:u32)->PhotoResult<Option<GrayImage>>{
    let(sw,sh)=paper.dimensions();let mut dark=GrayImage::new(sw,sh);
    // SAFETY: source is packed RGB and dest is a full same-sized grayscale plane.
    if !unsafe{aa_otsu_rgb(paper.as_ptr(),sw.try_into()?,sh.try_into()?,dark.as_mut_ptr())}{return Err("desk background threshold failed".into());}
    let(labs,_)=components(&dark)?;let at=|x:u32,y:u32|labs[(y*sw+x) as usize];
    let centers:Vec<_>=boxes.iter().map(|b|at((b[0]+b[2]) as u32*sw/(2*w),(b[1]+b[3]) as u32*sh/(2*h))).collect();
    let region=centers[0];if region==0 || region!=centers[1]{return Ok(None);}
    let sides=[(0..sw).any(|x|at(x,0)==region),(0..sw).any(|x|at(x,sh-1)==region),
        (0..sh).any(|y|at(0,y)==region),(0..sh).any(|y|at(sw-1,y)==region)];
    Ok((sides.into_iter().filter(|t|*t).count()>=2).then_some(dark))
}

pub(crate) fn read_letter(ocr:&mut PageOcr,image:&RgbImage,strict:bool)->PhotoResult<Option<String>>{
    let mut padded=RgbImage::from_pixel(image.width()+24,image.height()+24,Rgb([255;3]));
    imageops::replace(&mut padded,image,12,12);let rows=ocr.rows(&padded,true,false)?;
    if let [(_,text,score)]=&rows[..]{
        let s=if strict{text.as_str()}else{text.trim()};
        if s.len()==1 && if strict{*score>=0.95 && matches!(s.as_bytes()[0],b'A'..=b'D')}else{matches!(s.as_bytes()[0],b'A'..=b'D'|b'a'..=b'd')}{
            return Ok(Some(s.to_ascii_uppercase()));
        }
    }
    Ok(None)
}

fn option_a(text:&str)->bool{
    let Some(t)=text.strip_prefix('A').and_then(|s|s.strip_prefix(['.','．','、']))else{return false;};
    t.trim_start().chars().next().is_some_and(|c|c.is_ascii_alphabetic())
}

fn question(text:&str)->bool{
    text.contains('?') && text.split(|c:char|!c.is_alphanumeric() && c!='_').any(|word|["what","why","which","who","how","when","where"].iter().any(|w|word.eq_ignore_ascii_case(w)))
}

pub fn recover(ocr:&mut PageOcr,image:&RgbImage,ink:&mut Ink)->PhotoResult<Option<Evidence>>{
    if ink.colour!="红"{return Ok(None);}
    let excluded=red_marks(&ink.mask)?;
    if !barrel(&ink.mask,&excluded)?{return Ok(None);}
    let(w,h)=image.dimensions();let(paper,shade)=paper_estimate(image)?;
    let Some(dark)=exterior(&paper,&excluded,w,h)?else{return Ok(None);};
    for &[x,y,r,b] in &excluded {for yy in y..b{for xx in x..r{ink.mask.as_mut()[(yy*w as i32+xx) as usize]=0;}}}
    let (scores,extra):(Vec<_>,Vec<_>)=image.pixels().zip(shade.pixels()).map(|(p,bg)|{
        let ratio:[f32;3]=std::array::from_fn(|i|f32::from(p[i])/f32::from(bg[i].max(1)));
        let peak=ratio[0].max(ratio[1]).max(ratio[2]).max(1e-5);
        let[r,g,b]=ratio.map(|v|255.0*v/peak);(f64::from(r-g.max(b)),r-g>1.3*(g-b).abs())
    }).unzip();
    let mut local=hysteresis(w,h,&scores,&extra)?;
    for (x,y,p) in local.enumerate_pixels_mut(){p[0]&=u8::from(dark.get_pixel(x*dark.width()/w,y*dark.height()/h)[0]==0);}
    let rows=ocr.rows(image,true,false)?;
    let starts:Vec<_>=rows.iter().filter(|(_,text,_)|option_a(text)).map(|(b,_,_)|b).collect();
    let stems:Vec<_>=rows.iter().filter(|(_,text,_)|question(text)).collect();
    let mut obs=Vec::new();
    for bb in red_marks(&local)? {
        let[x,y,r,b]=bb;let cx=f64::from(x+r)/2.0;let cy=f64::from(y+b)/2.0;
        let mut owners=Vec::new();
        for &&[left,top,_,bottom] in &starts{
            let line=bottom-top;
            if cx<f64::from(left-line) || cx>f64::from(left)+f64::from(line)/4.0 || cy<f64::from(top) || cy>f64::from(bottom)+f64::from(line)/2.0 ||
                r-x>2*line || b-y>2*line{continue;}
            let matches:Vec<_>=stems.iter().filter(|(rect,_,_)|(rect[0]-left).abs()<line && rect[1]<top && (top-2*line..=bottom).contains(&rect[3])).collect();
            if let [only]=&matches[..]{owners.push(&only.1);}
        }
        let [owner]=&owners[..]else{continue;};
        let glyph=RgbImage::from_fn((r-x) as u32,(b-y) as u32,|xx,yy|Rgb([if local.get_pixel(xx+x as u32,yy+y as u32)[0]==0{255}else{0};3]));
        if let Some(letter)=read_letter(ocr,&glyph,false)?{
            for yy in y..b{for xx in x..r{let i=(yy*w as i32+xx) as usize;ink.mask.as_mut()[i]|=local.as_raw()[i];}}
            obs.push((bb,letter,(*owner).clone()));
        }
    }
    let boxes=red_marks(&ink.mask)?;Ok(Some(Evidence{excluded,observations:obs,boxes}))
}
