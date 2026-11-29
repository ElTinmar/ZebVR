from vispy import gloo, app
from typing import Tuple, Callable
import sys
from multiprocessing import Process, Value, Event
import time
import numpy as np
from numpy.typing import NDArray
import json
from image_tools import im2single, enhance, im2rgb, im2uint8, im2gray, bwareafilter_props
import cv2
from geometry import homogeneous_coord_2d
from enum import IntEnum
from functools import partial
from camera_tools import Camera
from qt_widgets import imshow, waitKey, destroyAllWindows
from pathlib import Path

RESIZED_HEIGHT = 512 # make sure that display fits on various screens
PROJECTOR_LATENCY_S = 0.1
MIN_WHITE_FRACTION = 0.2

class Pattern(IntEnum):
    DOTS = 0
    HBAR = 1
    VBAR = 2

VERT_SHADER_CALIBRATION = """
attribute float a_radius;
attribute float a_bar_width;
attribute vec2 a_point;
attribute vec2 a_position;

varying vec2 v_point;
varying float v_radius;
varying float v_bar_width;

void main()
{
    gl_Position = vec4(a_position, 0.0, 1.0);
    v_point = a_point;
    v_radius = a_radius;
    v_bar_width = a_bar_width;
} 
"""

FRAG_SHADER_CALIBRATION = """
varying vec2 v_point;
varying float v_radius;
varying float v_bar_width;
uniform vec2 u_pixel_scaling;
uniform int u_pattern;

const int DOTS = 0;
const int HBAR = 1;
const int VBAR = 2;

void main()
{
    gl_FragColor = vec4(0.0,0.0,0.0,1.0);
    vec2 pix_coords = u_pixel_scaling * gl_FragCoord.xy;

    if (u_pattern == DOTS) {
        if (distance(pix_coords, v_point) <= v_radius) {
            gl_FragColor = vec4(1.0,1.0,1.0,1.0);
        }
    }

    if (u_pattern == HBAR) {
        if ( abs(pix_coords.y - v_point.y) <= v_bar_width ) {
            gl_FragColor = vec4(1.0,1.0,1.0,1.0);
        }
    }
    
    if (u_pattern == VBAR) {
        if ( abs(pix_coords.x - v_point.x) <= v_bar_width ) {
            gl_FragColor = vec4(1.0,1.0,1.0,1.0);
        }
    }
}
"""

class Projector(app.Canvas, Process):

    def __init__(
            self, 
            window_size: Tuple[int, int] = (1280, 720),
            window_position: Tuple[int, int] = (0,0),
            window_decoration: bool = False,
            pixel_scaling: Tuple[float, float] = (1.0,1.0),
            radius: float = 10,
            bar_width: float = 10,
            *args,
            **kwargs
        ) -> None:
            
            Process.__init__(self, *args, **kwargs)
            
            self.window_size = window_size
            self.window_position = window_position
            self.window_decoration = window_decoration 
            self.pixel_scaling = pixel_scaling
            self.radius = radius
            self.bar_width = bar_width
            self.x = Value('f', 0)
            self.y = Value('f', 0)
            self.pattern = Value('i', 0)
            self.ready = Event()

    def initialize(self):
        # this needs to happen in the process where the window is displayed

        app.Canvas.__init__(
            self, 
            size=self.window_size, # (width, height)
            decorate=self.window_decoration, 
            position=self.window_position, 
            keys='interactive'
        )

        self.program = gloo.Program(VERT_SHADER_CALIBRATION, FRAG_SHADER_CALIBRATION)

        # set attributes, these must be present in the vertex shader
        self.program['a_radius'] = self.radius
        self.program['a_bar_width'] = self.bar_width
        self.program['a_point'] =  [0, 0]
        self.program['a_position'] = [(-1, -1), (-1, +1),
                                    (+1, -1), (+1, +1)]
        self.program['u_pixel_scaling'] = self.pixel_scaling
        self.program['u_pattern'] = -1
        
        self.timer = app.Timer('auto', self.on_timer)
        self.timer.start()
        self.show()

    def on_timer(self, event):
        self.program['a_point'] = [self.x.value, self.y.value]
        self.program['u_pattern'] = self.pattern.value
        self.update()

    def on_draw(self, event):
        gloo.clear('black')
        self.program.draw('triangle_strip')
        self.ready.set()

    def draw_point(self, x: int, y: int):
        self.x.value = x
        self.y.value = y
        self.pattern.value = Pattern.DOTS

    def draw_vertical_bar(self, x: int):
        self.x.value = x
        self.pattern.value = Pattern.VBAR

    def draw_horizontal_bar(self, y: int):
        self.y.value = y
        self.pattern.value = Pattern.HBAR

    def run(self):
        self.initialize()
        if sys.flags.interactive != 1:
            app.run()

def fresh_frame(camera: Camera) -> NDArray:
    time.sleep(PROJECTOR_LATENCY_S)
    camera.flush()
    camera.get_frame() # in flight when flushed, may predate the pattern
    return camera.get_frame()

def bar_intensity_profile(
    camera: Camera,
    fps_bars: int,
    coord: NDArray,
    bar_fun: Callable,
    enhance_fun:Callable
) -> Tuple[float, float, NDArray, NDArray]:
    '''
    Projects a bar across one dimension of the FOV and computes intensity profile.
    Also returns the darkest and brightest value seen at each pixel.
    '''
    
    intensity_profile = np.zeros_like(coord) 
    dark, white = np.inf, -np.inf
   
    camera.set_framerate(fps_bars)
    camera.start_acquisition() 

    for i, x in enumerate(coord):
        bar_fun(x)
        frame = fresh_frame(camera)
        image = enhance_fun(im2single(im2gray(frame['image'])))
        intensity_profile[i] = np.sum(image)
        dark = np.minimum(dark, image)
        white = np.maximum(white, image)

        (height, width) = image.shape[:2]
        resized_width = int(RESIZED_HEIGHT * width/height)
        disp = cv2.resize(im2rgb(im2uint8(image)), (resized_width, RESIZED_HEIGHT))
        seen = intensity_profile[:i+1]
        profile = (seen - seen.min()) / (np.ptp(seen) or 1)
        curve = np.column_stack((
            np.linspace(0, resized_width-1, len(coord))[:i+1],
            (RESIZED_HEIGHT-1) * (1 - profile)
        ))
        cv2.polylines(disp, [np.int32(curve)], False, (0,0,255), 2)
        cv2.line(disp, (0, RESIZED_HEIGHT//2), (resized_width, RESIZED_HEIGHT//2), (0,0,255), 1)
        imshow('calibration', disp)
        waitKey(1)
    
    camera.stop_acquisition()
    destroyAllWindows()

    threshold = (intensity_profile.min() + intensity_profile.max()) / 2
    vbar = np.argwhere(intensity_profile >= threshold)
    x_start, x_stop = coord[vbar[0]], coord[vbar[-1]]

    return (x_start[0], x_stop[0], dark, white)

def dots_position(
    camera: Camera,
    fps_dots: int,
    x_start: float,
    x_stop: float,
    y_start: float,
    y_stop: float,
    dots_num_steps: int,
    dot_detection_threshold: float,
    dot_fun: Callable,
    enhance_fun:Callable,
    dark: NDArray,
    white: NDArray
) -> Tuple[NDArray,NDArray]:
    
    span = white - dark
    span = np.maximum(span, MIN_WHITE_FRACTION * span.max())

    # create grid of dots 
    X,Y = np.meshgrid(
        np.linspace(x_start, x_stop, dots_num_steps), 
        np.linspace(y_start, y_stop, dots_num_steps)
    )
    pts_proj = np.vstack([X.ravel(), Y.ravel()]).T
    pts_cam = np.nan * np.ones_like(pts_proj)
    
    # processing takes longer because of blob detection
    # need a lower frame rate
    camera.set_framerate(fps_dots)
    camera.start_acquisition()

    for idx, pt in enumerate(pts_proj):
            
        # project point
        dot_fun(*pt)

        # get camera frame 
        frame = fresh_frame(camera)
        image = enhance_fun(im2single(im2gray(frame['image'])))
        image = np.clip((image - dark) / span, 0, 1)
        
        mask = (image >= dot_detection_threshold)
        blobs = bwareafilter_props(mask, min_size = 0, max_size = 20_000)

        image = im2rgb(im2uint8(image))
        if blobs:
            y, x = max(blobs, key=lambda blob: blob.area).centroid
            pts_cam[idx,:] = x, y
            image = cv2.circle(image, (int(x), int(y)), 4, (0,0,255), -1)

        (height, width) = image.shape[:2]
        resized_width = int(RESIZED_HEIGHT * width/height)
        disp = cv2.resize(image,(resized_width, RESIZED_HEIGHT))
        imshow('calibration', disp)
        waitKey(1)

    camera.stop_acquisition()
    destroyAllWindows()

    return pts_proj, pts_cam
    
def registration(
    camera_constructor: Callable,
    exposure_microsec: int,
    cam_height: int,
    cam_width: int,
    cam_gain: float,
    fps_bars: int, # Needs to be slow enough for processing of bars
    fps_dots: int, # Needs to be slow enough for processing of dots
    cam_offset_x: int,
    cam_offset_y: int,
    proj_width: int,
    proj_height: int,
    proj_pos: Tuple[int, int],
    registration_file: str | Path, 
    contrast: float,
    brightness: float,
    gamma: float,
    blur_size_px: float,
    dot_radius: float,
    bar_width: float,
    bar_num_steps: int,
    dots_num_steps: int,
    dot_detection_threshold: float,
    pixel_scaling: Tuple[float, float] = (1.0, 1.0), # only for exotic devices such as Lightcrafters in native mode
):
    
    registration_file = Path(registration_file)

    proj = Projector(
        window_size=(proj_width, proj_height), 
        window_position=proj_pos, 
        radius=dot_radius,
        bar_width=bar_width,
        pixel_scaling=pixel_scaling
    )
    proj.start()

    camera = camera_constructor()
    camera.set_exposure(exposure_microsec)
    camera.set_gain(cam_gain)
    camera.set_height(cam_height)
    camera.set_width(cam_width)
    camera.set_offsetX(cam_offset_x)
    camera.set_offsetY(cam_offset_y)

    enhance_fun = partial(
        enhance,             
        contrast=contrast,
        gamma=gamma,
        brightness=brightness,
        blur_size_px=blur_size_px,
        medfilt_size_px=None
    )

    # make sure that everything is initialized
    proj.ready.wait()
    time.sleep(2)     

    x_start, x_stop, dark_x, white_x = bar_intensity_profile(
        camera=camera,
        fps_bars=fps_bars,
        coord=np.linspace(0, proj_width, bar_num_steps),
        bar_fun=proj.draw_vertical_bar,
        enhance_fun=enhance_fun
    )
    
    y_start, y_stop, dark_y, white_y = bar_intensity_profile(
        camera=camera,
        fps_bars=fps_bars,
        coord=np.linspace(0,proj_height, bar_num_steps),
        bar_fun=proj.draw_horizontal_bar,
        enhance_fun=enhance_fun
    )
    
    # make sure no dot on the edge
    x_offset = int(5/100*(x_stop-x_start))
    y_offset = int(5/100*(y_stop-y_start))
    x_start += x_offset
    x_stop -= x_offset
    y_start += y_offset
    y_stop -= y_offset

    print(f'Bounding box (topleft, bottomright): {(x_start, y_start),(x_stop, y_stop)}')

    pts_proj, pts_cam = dots_position(
        camera=camera,
        fps_dots=fps_dots,
        x_start=x_start,
        x_stop=x_stop,
        y_start=y_start,
        y_stop=y_stop,
        dots_num_steps=dots_num_steps,
        dot_detection_threshold=dot_detection_threshold,
        dot_fun=proj.draw_point,
        enhance_fun=enhance_fun,
        dark=np.minimum(dark_x, dark_y),
        white=np.maximum(white_x, white_y)
    )

    proj.terminate()

    ## Compute transformation --------------------

    # remove NaNs
    nans = np.isnan(pts_cam).any(axis=1)
    pts_cam = pts_cam[~nans]
    pts_proj = pts_proj[~nans]

    # compute least-square estimate of the transformation and output to json
    transformation = np.linalg.lstsq(homogeneous_coord_2d(pts_cam), homogeneous_coord_2d(pts_proj), rcond=None)[0]
    transformation = np.transpose(transformation)
    transformation[2] = np.array([0, 0, 1])
    calibration = {}
    calibration['cam_to_proj'] = transformation.tolist()
    calibration['proj_to_cam'] = np.linalg.inv(transformation).tolist()
    
    registration_file.parent.mkdir(parents=True, exist_ok=True)
    with open(registration_file,'w') as f:
        json.dump(calibration, f)

