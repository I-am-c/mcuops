        ; SPDX-License-Identifier: MIT
        PRESERVE8
        THUMB

        AREA    RESET, DATA, READONLY, ALIGN=2
        DCD     0x20005000                 ; Initial MSP: top of 20 KiB SRAM
        DCD     Reset_Handler
        DCD     Default_Handler           ; NMI
        DCD     Default_Handler           ; HardFault
        DCD     Default_Handler           ; MemManage
        DCD     Default_Handler           ; BusFault
        DCD     Default_Handler           ; UsageFault
        DCD     0, 0, 0, 0
        DCD     Default_Handler           ; SVCall
        DCD     Default_Handler           ; DebugMonitor
        DCD     0
        DCD     Default_Handler           ; PendSV
        DCD     Default_Handler           ; SysTick
        GBLA    IRQ_COUNT
IRQ_COUNT SETA  43
        WHILE   IRQ_COUNT > 0
        DCD     Default_Handler           ; STM32F103 medium-density IRQ
IRQ_COUNT SETA  IRQ_COUNT - 1
        WEND

        AREA    BOOT, CODE, READONLY
        EXPORT  Reset_Handler
        IMPORT  blink_run

Reset_Handler PROC
        BL      blink_run
        B       Default_Handler
        ENDP

Default_Handler PROC
        B       Default_Handler
        ENDP

        END
