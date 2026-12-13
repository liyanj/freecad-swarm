"""Create an editable FreeCAD part when run through freecad-swarm."""

import FreeCAD as App
import Part

doc = App.newDocument("NativePart")
body = doc.addObject("PartDesign::Body", "Body")
profile = body.newObject("Sketcher::SketchObject", "Profile")
profile.addGeometry(Part.Circle(App.Vector(), App.Vector(0, 0, 1), 10), False)
pad = body.newObject("PartDesign::Pad", "Pad")
pad.Profile = profile
pad.Length = 6
profile.Visibility = False
