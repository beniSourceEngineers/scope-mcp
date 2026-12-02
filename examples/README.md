Start the session for the leCroy with 
`uv run --extra gui python examples/lecroy_hdo6034_gui.py "TCPIP0::<ip>::inst0::INSTR"`
The scope needs to be in the mode LXI (VXI-11)

Start the session for the Tektronix TDS3044B with
`uv run --extra gui python examples/tektronix_tds3044b_gui.py http://<ip>`
This uses the scope's e*Scope web interface; firmware v3.36 has no VXI-11 server.
